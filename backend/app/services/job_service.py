from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from pathlib import Path
import re
import shutil
import stat
import time
import uuid

from fastapi import UploadFile
from sqlalchemy import func, literal_column, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_tooling_readiness
from app.db.database import session_scope
from app.models.job import (
    ACTIVE_JOB_STATUSES,
    ALLOWED_TRANSITIONS,
    JobStatus,
    MediaJob,
    TERMINAL_JOB_STATUSES,
    utc_now,
)
from app.schemas.job import JobListResponse, JobResponse, JobSummaryCounts
from app.services.media_probe_service import (
    AUDIO_EXTENSIONS,
    SIGNATURE_PREFIX_BYTES,
    VIDEO_EXTENSIONS,
    extract_safe_display_filename,
    validate_file_signature,
)

logger = logging.getLogger("mediflow.jobs")

@dataclass(frozen=True)
class OutputFormatMetadata:
    """Centralized output format metadata shared by validation and downloads."""

    canonical_format: str
    media_kind: str
    extension: str
    mime_type: str
    default_quality_preset: str
    conversion_implemented: bool


OUTPUT_FORMAT_METADATA: dict[str, OutputFormatMetadata] = {
    "mp4": OutputFormatMetadata(
        canonical_format="MP4",
        media_kind="video",
        extension=".mp4",
        mime_type="video/mp4",
        default_quality_preset="High",
        conversion_implemented=True,
    ),
    "mp3": OutputFormatMetadata(
        canonical_format="MP3",
        media_kind="audio",
        extension=".mp3",
        mime_type="audio/mpeg",
        default_quality_preset="Medium",
        conversion_implemented=True,
    ),
    "wav": OutputFormatMetadata(
        canonical_format="WAV",
        media_kind="audio",
        extension=".wav",
        mime_type="audio/wav",
        default_quality_preset="High",
        conversion_implemented=False,
    ),
}

OUTPUT_FORMAT_MAP: dict[str, tuple[str, str, str]] = {
    key: (spec.canonical_format, spec.media_kind, spec.extension)
    for key, spec in OUTPUT_FORMAT_METADATA.items()
    if spec.conversion_implemented
}
QUALITY_PRESET_MAP: dict[str, str] = {
    "high": "High",
    "medium": "Medium",
    "low": "Low",
}
SAFE_STEM_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")


class JobServiceError(Exception):
    """Domain error mapped cleanly to HTTP error responses."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class InvalidJobTransitionError(JobServiceError):
    def __init__(self, message: str = "Invalid job state transition.") -> None:
        super().__init__(message, status_code=409)


class StorageCleanupError(JobServiceError):
    def __init__(self, message: str = "Failed to clean up job staging storage.") -> None:
        super().__init__(message, status_code=500)


def validate_job_uuid(job_id: str) -> str:
    try:
        parsed = uuid.UUID(job_id)
    except (ValueError, AttributeError, TypeError) as exc:
        raise JobServiceError("Invalid job ID format.", status_code=400) from exc
    return str(parsed)


def get_output_format_metadata(raw_format: str) -> OutputFormatMetadata:
    """Resolve centralized extension, MIME type, and defaults for a known output format."""
    key = (raw_format or "").strip().lower()
    spec = OUTPUT_FORMAT_METADATA.get(key)
    if spec is None:
        raise JobServiceError(
            "Unsupported output format. Supported metadata formats: MP4, MP3, WAV.",
            status_code=400,
        )
    return spec


def get_default_quality_preset(raw_format: str) -> str:
    """Return the format-aware default quality preset (`High` for MP4/WAV, `Medium` for MP3)."""
    return get_output_format_metadata(raw_format).default_quality_preset


def normalize_output_format(
    raw_format: str,
    *,
    require_implemented: bool = True,
) -> tuple[str, str, str]:
    key = (raw_format or "").strip().lower()
    spec = OUTPUT_FORMAT_METADATA.get(key)
    if spec is None:
        raise JobServiceError(
            "Unsupported output format. Enabled conversion formats: MP4, MP3.",
            status_code=400,
        )
    if require_implemented and not spec.conversion_implemented:
        raise JobServiceError(
            (
                f"{spec.canonical_format} conversion is not yet enabled in Milestone 6.4.3. "
                "Enabled conversion formats: MP4, MP3."
            ),
            status_code=400,
        )
    return spec.canonical_format, spec.media_kind, spec.extension


def ensure_output_tooling_ready(
    canonical_output_format: str,
    settings: Settings,
) -> None:
    """Reject jobs targeting an implemented format when required FFmpeg/FFprobe tooling is missing."""
    tooling = get_tooling_readiness(settings)
    if canonical_output_format == "MP3" and not tooling["mp3_conversion"]:
        raise JobServiceError(
            "MP3 conversion tooling (FFmpeg libmp3lame/mp3 and FFprobe) is currently unavailable on the server.",
            status_code=503,
        )


def normalize_quality_preset(
    raw_preset: str | None,
    *,
    output_format: str = "MP4",
) -> str:
    if raw_preset is None:
        return get_default_quality_preset(output_format)
    key = raw_preset.strip().lower()
    if key not in QUALITY_PRESET_MAP:
        raise JobServiceError(
            "Unsupported quality preset. Allowed: High, Medium, Low.",
            status_code=400,
        )
    return QUALITY_PRESET_MAP[key]


def resolve_download_metadata(
    output_format: str,
    input_filename: str,
    *,
    require_implemented: bool = True,
) -> tuple[str, str]:
    """Return (safe_download_filename, mime_type) for a persisted job output format."""
    spec = get_output_format_metadata(output_format)
    if require_implemented and not spec.conversion_implemented:
        raise JobServiceError(
            f"Downloads for format '{spec.canonical_format}' are not available because conversion is not implemented.",
            status_code=400,
        )
    return build_intended_output_filename(input_filename, spec.extension), spec.mime_type


def build_intended_output_filename(input_filename: str, output_ext: str) -> str:
    stem = Path(input_filename).stem
    safe_stem = SAFE_STEM_PATTERN.sub("_", stem).strip("._-")[:80] or "media"
    return f"{safe_stem}_converted{output_ext}"


def job_to_response(job: MediaJob) -> JobResponse:
    """Serialize MediaJob safely without ever leaking paths or owner hashes."""
    spec = OUTPUT_FORMAT_METADATA.get((job.output_format or "").strip().lower())
    is_downloadable = (
        job.status == JobStatus.COMPLETED.value
        and bool(job.output_path)
        and spec is not None
        and spec.conversion_implemented
    )
    download_url = f"/api/jobs/{job.id}/download" if is_downloadable else None
    return JobResponse(
        id=job.id,
        status=job.status,
        media_kind=job.media_kind,
        input_filename=job.input_filename,
        output_filename=job.output_filename,
        input_size_bytes=job.input_size_bytes,
        output_size_bytes=job.output_size_bytes,
        input_format=job.input_format,
        output_format=job.output_format,
        quality_preset=job.quality_preset,
        duration_seconds=job.duration_seconds,
        progress_percent=job.progress_percent,
        error_code=job.error_code,
        error_message=job.error_message,
        download_url=download_url,
        created_at=job.created_at,
        updated_at=job.updated_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        expires_at=job.expires_at,
    )


def transition_job_status(
    session: Session,
    job_id: str,
    allowed_from: Iterable[JobStatus],
    to_status: JobStatus,
    *,
    now: datetime | None = None,
    require_not_cancelled: bool = False,
    **updates,
) -> MediaJob:
    """Atomically transition job state via conditional SQL UPDATE checking rowcount."""
    source_states = tuple(allowed_from)
    if not source_states:
        raise InvalidJobTransitionError("At least one source state is required.")

    for src in source_states:
        if to_status not in ALLOWED_TRANSITIONS[src]:
            raise InvalidJobTransitionError(
                f"Transition from '{src.value}' to '{to_status.value}' is not permitted."
            )

    ts = now or utc_now()
    conditions = [
        MediaJob.id == job_id,
        MediaJob.status.in_([state.value for state in source_states]),
    ]
    if require_not_cancelled:
        conditions.append(MediaJob.cancel_requested.is_(False))

    stmt = (
        update(MediaJob)
        .where(*conditions)
        .values(status=to_status.value, updated_at=ts, **updates)
    )
    result = session.execute(stmt)
    if result.rowcount != 1:
        raise InvalidJobTransitionError(
            "Job state changed concurrently, was cancelled, or is already in a terminal state."
        )

    session.flush()
    updated_job = session.get(MediaJob, job_id)
    if updated_job is None:
        raise JobServiceError("Job not found.", status_code=404)
    return updated_job


def update_job_progress(
    session: Session,
    job_id: str,
    progress_percent: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Persist monotonic processing progress cleanly without overwriting cancelled/terminal rows."""
    clamped = max(0, min(99, int(progress_percent)))
    stmt = (
        update(MediaJob)
        .where(
            MediaJob.id == job_id,
            MediaJob.status == JobStatus.PROCESSING.value,
            MediaJob.cancel_requested.is_(False),
            MediaJob.progress_percent < clamped,
        )
        .values(progress_percent=clamped, updated_at=now or utc_now())
    )
    return session.execute(stmt).rowcount == 1


def _ensure_safe_inputs_root(settings: Settings) -> Path:
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    if settings.storage_dir.is_symlink():
        raise JobServiceError("Storage directory configuration is unsafe.", status_code=500)
    inputs_root = settings.inputs_dir
    inputs_root.mkdir(parents=True, exist_ok=True)
    if inputs_root.is_symlink():
        raise JobServiceError("Input staging directory configuration is unsafe.", status_code=500)
    return inputs_root.resolve()


def resolve_safe_input_file(settings: Settings, relative_input_path: str | None) -> Path | None:
    """Resolve stored relative input path strictly inside `inputs_dir` without following symlinks."""
    if not relative_input_path:
        return None
    if settings.storage_dir.is_symlink() or settings.inputs_dir.is_symlink():
        return None
    storage_root = settings.storage_dir.resolve()
    inputs_root = settings.inputs_dir.resolve()
    candidate = storage_root / relative_input_path

    if candidate.is_symlink() or candidate.parent.is_symlink():
        return None
    resolved = candidate.resolve()
    if not resolved.is_relative_to(inputs_root):
        return None
    if not resolved.is_file():
        return None
    return resolved


def resolve_safe_output_file(settings: Settings, relative_output_path: str | None) -> Path | None:
    """Resolve stored relative output path strictly inside `outputs_dir` without following symlinks."""
    if not relative_output_path:
        return None
    if settings.storage_dir.is_symlink() or settings.outputs_dir.is_symlink():
        return None
    storage_root = settings.storage_dir.resolve()
    outputs_root = settings.outputs_dir.resolve()
    candidate = storage_root / relative_output_path

    if candidate.is_symlink() or candidate.parent.is_symlink():
        return None
    resolved = candidate.resolve()
    if not resolved.is_relative_to(outputs_root):
        return None
    if not resolved.is_file():
        return None
    return resolved


def _validated_job_cleanup_targets(
    settings: Settings,
    job_id: str,
    *,
    remove_inputs: bool = False,
    remove_work: bool = False,
    remove_outputs: bool = False,
) -> list[tuple[Path, str]]:
    validated_id = validate_job_uuid(job_id)
    targets: list[tuple[Path, str]] = []
    if remove_inputs:
        targets.append((settings.inputs_dir, validated_id))
    if remove_work:
        targets.append((settings.work_dir, f"mfjob_{validated_id}"))
    if remove_outputs:
        targets.append((settings.outputs_dir, validated_id))
    return targets


def _rmtree_with_windows_retry(target_dir: Path, *, max_attempts: int = 3) -> None:
    def _handle_readonly(func, path_str, _exc_info) -> None:
        target = Path(path_str)
        if target.is_symlink():
            raise OSError("Refusing to alter permissions on a symlink.")
        os.chmod(path_str, stat.S_IWRITE | stat.S_IREAD)
        func(path_str)

    last_exc: OSError | None = None
    for attempt in range(max_attempts):
        try:
            if not target_dir.exists():
                return
            shutil.rmtree(target_dir, onexc=_handle_readonly)
            return
        except OSError as exc:
            last_exc = exc
            if attempt < max_attempts - 1:
                time.sleep(0.05 * (attempt + 1))

    if last_exc is not None:
        raise last_exc


def strict_cleanup_job_directories(
    settings: Settings,
    job_id: str,
    *,
    remove_inputs: bool = False,
    remove_work: bool = False,
    remove_outputs: bool = False,
) -> None:
    """
    Strictly remove and confirm absence of a job's directories under configured roots.

    Raises StorageCleanupError if symlinks are encountered, containment fails, or any
    target directory still exists after removal attempts.
    """
    if settings.storage_dir.is_symlink():
        raise StorageCleanupError("Storage root symlink configuration is unsafe.")

    for parent_dir, child_name in _validated_job_cleanup_targets(
        settings,
        job_id,
        remove_inputs=remove_inputs,
        remove_work=remove_work,
        remove_outputs=remove_outputs,
    ):
        if parent_dir.is_symlink():
            raise StorageCleanupError("Staging parent directory cannot be a symlink.")
        if not parent_dir.exists():
            continue
        if not parent_dir.is_dir():
            raise StorageCleanupError("Staging parent path is not a directory.")

        parent_root = parent_dir.resolve()
        candidate = parent_root / child_name
        if candidate.is_symlink():
            raise StorageCleanupError("Refusing to follow symlinked job directory.")
        if not candidate.exists():
            continue

        resolved = candidate.resolve()
        if resolved == parent_root or not resolved.is_relative_to(parent_root):
            raise StorageCleanupError("Resolved job directory escapes staging root.")

        try:
            _rmtree_with_windows_retry(resolved)
        except OSError as exc:
            raise StorageCleanupError("Failed to delete job staging directory cleanly.") from exc

        if candidate.exists() or candidate.is_symlink():
            raise StorageCleanupError("Job staging directory still exists after cleanup.")


def cleanup_job_directories(
    settings: Settings,
    job_id: str,
    *,
    remove_inputs: bool = False,
    remove_work: bool = False,
    remove_outputs: bool = False,
) -> None:
    """Best-effort safe cleanup of per-job directories under configured roots (no symlinks)."""
    if settings.storage_dir.is_symlink():
        return

    for parent_dir, child_name in _validated_job_cleanup_targets(
        settings,
        job_id,
        remove_inputs=remove_inputs,
        remove_work=remove_work,
        remove_outputs=remove_outputs,
    ):
        if parent_dir.is_symlink() or not parent_dir.is_dir():
            continue
        parent_root = parent_dir.resolve()
        candidate = parent_root / child_name
        if candidate.is_symlink() or not candidate.exists():
            continue
        resolved = candidate.resolve()
        if resolved != parent_root and resolved.is_relative_to(parent_root):
            shutil.rmtree(resolved, ignore_errors=True)


async def stage_job_upload(
    upload: UploadFile,
    job_id: str,
    extension: str,
    settings: Settings,
) -> tuple[Path, str, int]:
    """Stream upload into a UUID-named job input directory with 200 MiB and signature checks."""
    inputs_root = _ensure_safe_inputs_root(settings)
    job_dir = inputs_root / job_id
    if job_dir.is_symlink():
        raise JobServiceError("Invalid job directory.", status_code=400)
    job_dir.mkdir(parents=True, exist_ok=True)

    staged_file = job_dir / f"{uuid.uuid4().hex}{extension}"
    if not staged_file.resolve().is_relative_to(inputs_root):
        shutil.rmtree(job_dir, ignore_errors=True)
        raise JobServiceError("Invalid job staging path.", status_code=400)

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
                    raise JobServiceError(
                        f"Uploaded file exceeds the maximum allowed size of {settings.max_upload_size_mb} MB.",
                        status_code=413,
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
            raise JobServiceError("Uploaded file is empty.", status_code=400)

        if not signature_validated:
            validate_file_signature(extension, bytes(prefix_buf))

        relative_path = f"inputs/{job_id}/{staged_file.name}"
        return job_dir, relative_path, total_bytes
    except BaseException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    finally:
        try:
            await upload.close()
        except Exception:
            pass


def validate_job_request_params(
    raw_filename: str | None,
    output_format: str,
    quality_preset: str | None,
    authorization_confirmed: bool,
    *,
    require_implemented: bool = True,
) -> tuple[str, str, str, str, str, str]:
    """Validate metadata fields upfront before staging upload bytes."""
    if not authorization_confirmed:
        raise JobServiceError(
            "Explicit authorization confirmation is required before creating a job.",
            status_code=400,
        )

    display_name, input_ext = extract_safe_display_filename(raw_filename)
    canonical_output_format, target_kind, output_ext = normalize_output_format(
        output_format,
        require_implemented=require_implemented,
    )
    canonical_quality = normalize_quality_preset(
        quality_preset,
        output_format=canonical_output_format,
    )

    if input_ext in VIDEO_EXTENSIONS:
        input_media_kind = "video"
    elif input_ext in AUDIO_EXTENSIONS:
        input_media_kind = "audio"
        if target_kind == "video":
            raise JobServiceError(
                "Cannot convert an audio file into a video output format.",
                status_code=400,
            )
    else:
        raise JobServiceError("Unsupported media file extension.", status_code=400)

    return (
        display_name,
        input_ext,
        input_media_kind,
        canonical_output_format,
        canonical_quality,
        output_ext,
    )


def create_job_record(
    session: Session,
    *,
    job_id: str,
    owner_token_hash: str,
    media_kind: str,
    input_filename: str,
    input_path: str,
    output_filename: str,
    input_size_bytes: int,
    input_format: str,
    output_format: str,
    quality_preset: str,
    authorization_confirmed: bool,
    output_ttl_minutes: int,
) -> MediaJob:
    now = utc_now()
    job = MediaJob(
        id=job_id,
        status=JobStatus.QUEUED.value,
        media_kind=media_kind,
        input_filename=input_filename,
        input_path=input_path,
        output_filename=output_filename,
        output_path=None,
        input_size_bytes=input_size_bytes,
        output_size_bytes=None,
        input_format=input_format,
        output_format=output_format,
        duration_seconds=None,
        progress_percent=0,
        error_code=None,
        owner_token_hash=owner_token_hash,
        quality_preset=quality_preset,
        authorization_confirmed=authorization_confirmed,
        cancel_requested=False,
        error_message=None,
        created_at=now,
        updated_at=now,
        started_at=None,
        completed_at=None,
        expires_at=now + timedelta(minutes=output_ttl_minutes),
    )
    session.add(job)
    session.flush()
    return job


def get_owned_job(
    session: Session,
    job_id: str,
    owner_token_hash: str | None,
) -> MediaJob:
    validated_id = validate_job_uuid(job_id)
    if not owner_token_hash:
        raise JobServiceError("Job not found.", status_code=404)

    stmt = select(MediaJob).where(
        MediaJob.id == validated_id,
        MediaJob.owner_token_hash == owner_token_hash,
    )
    job = session.scalar(stmt)
    if job is None:
        raise JobServiceError("Job not found.", status_code=404)
    return job


def list_owned_jobs(
    session: Session,
    owner_token_hash: str | None,
    *,
    limit: int = 20,
    offset: int = 0,
    status_filter: JobStatus | None = None,
) -> JobListResponse:
    if not owner_token_hash:
        return JobListResponse(
            summary=JobSummaryCounts(),
            items=[],
            limit=limit,
            offset=offset,
            total_matching=0,
        )

    counts_stmt = (
        select(MediaJob.status, func.count(MediaJob.id))
        .where(MediaJob.owner_token_hash == owner_token_hash)
        .group_by(MediaJob.status)
    )
    counts_by_status = {row[0]: int(row[1]) for row in session.execute(counts_stmt).all()}
    total_all = sum(counts_by_status.values())

    summary = JobSummaryCounts(
        total=total_all,
        queued=counts_by_status.get(JobStatus.QUEUED.value, 0),
        validating=counts_by_status.get(JobStatus.VALIDATING.value, 0),
        processing=counts_by_status.get(JobStatus.PROCESSING.value, 0),
        completed=counts_by_status.get(JobStatus.COMPLETED.value, 0),
        failed=counts_by_status.get(JobStatus.FAILED.value, 0),
        cancelled=counts_by_status.get(JobStatus.CANCELLED.value, 0),
        expired=counts_by_status.get(JobStatus.EXPIRED.value, 0),
    )

    items_stmt = select(MediaJob).where(MediaJob.owner_token_hash == owner_token_hash)
    count_matching_stmt = select(func.count(MediaJob.id)).where(
        MediaJob.owner_token_hash == owner_token_hash
    )

    if status_filter is not None:
        items_stmt = items_stmt.where(MediaJob.status == status_filter.value)
        count_matching_stmt = count_matching_stmt.where(
            MediaJob.status == status_filter.value
        )

    total_matching = int(session.scalar(count_matching_stmt) or 0)
    rows = session.scalars(
        items_stmt.order_by(MediaJob.created_at.desc(), literal_column("rowid").desc())
        .limit(limit)
        .offset(offset)
    ).all()

    return JobListResponse(
        summary=summary,
        items=[job_to_response(row) for row in rows],
        limit=limit,
        offset=offset,
        total_matching=total_matching,
    )


def _apply_conditional_cancellation(
    session: Session,
    validated_id: str,
    owner_token_hash: str,
    now: datetime,
) -> tuple[str, MediaJob | None]:
    """
    Attempt direct conditional cancellation without a prior read snapshot.

    Returns ("cancelled", job), ("cancel_requested", job), or ("miss", None).
    """
    queued_stmt = (
        update(MediaJob)
        .where(
            MediaJob.id == validated_id,
            MediaJob.owner_token_hash == owner_token_hash,
            MediaJob.status == JobStatus.QUEUED.value,
        )
        .values(
            status=JobStatus.CANCELLED.value,
            cancel_requested=True,
            error_code="CANCELLED_BY_USER",
            error_message="Job cancelled by user request.",
            completed_at=now,
            updated_at=now,
        )
    )
    if session.execute(queued_stmt).rowcount == 1:
        session.flush()
        return "cancelled", session.get(MediaJob, validated_id)

    active_stmt = (
        update(MediaJob)
        .where(
            MediaJob.id == validated_id,
            MediaJob.owner_token_hash == owner_token_hash,
            MediaJob.status.in_([JobStatus.VALIDATING.value, JobStatus.PROCESSING.value]),
        )
        .values(cancel_requested=True, updated_at=now)
    )
    if session.execute(active_stmt).rowcount == 1:
        session.flush()
        return "cancel_requested", session.get(MediaJob, validated_id)

    return "miss", None


def cancel_owned_job(
    session: Session,
    job_id: str,
    owner_token_hash: str | None,
) -> MediaJob:
    validated_id = validate_job_uuid(job_id)
    if not owner_token_hash:
        raise JobServiceError("Job not found.", status_code=404)

    now = utc_now()
    outcome, updated = _apply_conditional_cancellation(
        session, validated_id, owner_token_hash, now
    )
    if outcome != "miss":
        assert updated is not None
        return updated

    existing = session.scalar(
        select(MediaJob).where(
            MediaJob.id == validated_id,
            MediaJob.owner_token_hash == owner_token_hash,
        )
    )
    if existing is None:
        raise JobServiceError("Job not found.", status_code=404)
    if existing.status in {state.value for state in TERMINAL_JOB_STATUSES}:
        raise InvalidJobTransitionError(
            f"Cannot cancel job in terminal state '{existing.status}'."
        )
    raise InvalidJobTransitionError(
        "Job transitioned concurrently before cancellation could be applied."
    )


def cancel_owned_job_concurrent(
    session_factory: sessionmaker[Session],
    job_id: str,
    owner_token_hash: str | None,
    *,
    max_attempts: int = 5,
) -> MediaJob:
    """
    Execute owner-scoped cancellation using short write-first SQLite transactions.

    Each conditional update runs in its own fresh transaction to prevent WAL
    read-snapshot upgrade failures (`SQLITE_BUSY_SNAPSHOT`) under concurrent worker updates.
    """
    validated_id = validate_job_uuid(job_id)
    if not owner_token_hash:
        raise JobServiceError("Job not found.", status_code=404)

    terminal_values = {state.value for state in TERMINAL_JOB_STATUSES}

    for attempt in range(max_attempts):
        try:
            # Tx 1: Try queued -> cancelled directly
            with session_scope(session_factory) as session:
                now = utc_now()
                queued_stmt = (
                    update(MediaJob)
                    .where(
                        MediaJob.id == validated_id,
                        MediaJob.owner_token_hash == owner_token_hash,
                        MediaJob.status == JobStatus.QUEUED.value,
                    )
                    .values(
                        status=JobStatus.CANCELLED.value,
                        cancel_requested=True,
                        error_code="CANCELLED_BY_USER",
                        error_message="Job cancelled by user request.",
                        completed_at=now,
                        updated_at=now,
                    )
                )
                if session.execute(queued_stmt).rowcount == 1:
                    session.flush()
                    cancelled_job = session.get(MediaJob, validated_id)
                    assert cancelled_job is not None
                    return cancelled_job

            # Tx 2: Fresh transaction attempting cancel_requested=True on validating/processing
            with session_scope(session_factory) as session:
                now = utc_now()
                active_stmt = (
                    update(MediaJob)
                    .where(
                        MediaJob.id == validated_id,
                        MediaJob.owner_token_hash == owner_token_hash,
                        MediaJob.status.in_(
                            [JobStatus.VALIDATING.value, JobStatus.PROCESSING.value]
                        ),
                    )
                    .values(cancel_requested=True, updated_at=now)
                )
                if session.execute(active_stmt).rowcount == 1:
                    session.flush()
                    active_job = session.get(MediaJob, validated_id)
                    assert active_job is not None
                    return active_job

            # Tx 3: Fresh read to distinguish missing/unowned (404), terminal (409), or race
            with session_scope(session_factory) as session:
                row = session.scalar(
                    select(MediaJob).where(
                        MediaJob.id == validated_id,
                        MediaJob.owner_token_hash == owner_token_hash,
                    )
                )
                if row is None:
                    raise JobServiceError("Job not found.", status_code=404)
                if row.status in terminal_values:
                    raise InvalidJobTransitionError(
                        f"Cannot cancel job in terminal state '{row.status}'."
                    )
        except OperationalError as exc:
            if attempt == max_attempts - 1:
                raise JobServiceError(
                    "Database is temporarily busy while cancelling the job. Please retry.",
                    status_code=503,
                ) from exc

        time.sleep(0.01 * (attempt + 1))

    raise InvalidJobTransitionError(
        "Job transitioned concurrently before cancellation could be applied."
    )


def recover_interrupted_jobs(
    session: Session,
    settings: Settings | None = None,
) -> list[str]:
    """
    Recover jobs after an abrupt server restart before the worker loop starts.

    - Interrupted active jobs (`validating`, `processing`) are marked `failed` with
      `WORKER_INTERRUPTED` and cleared of any uncompleted `work/` or promoted
      `outputs/` artifacts without touching unrelated jobs or diagnostic `inputs/`.
    - Remaining `queued` jobs are returned in FIFO order for bounded dispatcher seeding.
    """
    now = utc_now()
    interrupted_ids = list(
        session.scalars(
            select(MediaJob.id).where(
                MediaJob.status.in_([JobStatus.VALIDATING.value, JobStatus.PROCESSING.value])
            )
        ).all()
    )

    if interrupted_ids:
        interrupted_stmt = (
            update(MediaJob)
            .where(
                MediaJob.id.in_(interrupted_ids),
                MediaJob.status.in_([JobStatus.VALIDATING.value, JobStatus.PROCESSING.value]),
            )
            .values(
                status=JobStatus.FAILED.value,
                error_code="WORKER_INTERRUPTED",
                error_message="Job was interrupted when the server stopped before completion.",
                output_path=None,
                output_size_bytes=None,
                completed_at=now,
                updated_at=now,
            )
        )
        interrupted_result = session.execute(interrupted_stmt)
        if interrupted_result.rowcount:
            logger.info(
                "startup_recovery_marked_interrupted_jobs",
                extra={"interrupted_count": interrupted_result.rowcount},
            )
        if settings is not None:
            for interrupted_id in interrupted_ids:
                cleanup_job_directories(
                    settings,
                    interrupted_id,
                    remove_work=True,
                    remove_outputs=True,
                )

    queued_ids = list(
        session.scalars(
            select(MediaJob.id)
            .where(MediaJob.status == JobStatus.QUEUED.value)
            .order_by(MediaJob.created_at.asc(), literal_column("rowid").asc())
        ).all()
    )
    if queued_ids:
        logger.info(
            "startup_recovery_found_queued_jobs",
            extra={"queued_count": len(queued_ids)},
        )
    return queued_ids


def fetch_eligible_queued_job_ids(
    session: Session,
    *,
    exclude_ids: Collection[str] = (),
    limit: int = 20,
) -> list[str]:
    """Fetch oldest `queued` job IDs in FIFO order, excluding IDs already tracked in memory."""
    if limit <= 0:
        return []
    stmt = select(MediaJob.id).where(MediaJob.status == JobStatus.QUEUED.value)
    if exclude_ids:
        stmt = stmt.where(MediaJob.id.not_in(list(exclude_ids)))
    stmt = stmt.order_by(MediaJob.created_at.asc(), literal_column("rowid").asc()).limit(limit)
    return list(session.scalars(stmt).all())


def count_queued_jobs(session: Session) -> int:
    return int(
        session.scalar(
            select(func.count(MediaJob.id)).where(MediaJob.status == JobStatus.QUEUED.value)
        )
        or 0
    )


def count_pending_jobs(session: Session) -> int:
    """Count durable unfinished jobs (`queued`, `validating`, `processing`) in SQLite."""
    active_values = [state.value for state in ACTIVE_JOB_STATUSES]
    return int(
        session.scalar(
            select(func.count(MediaJob.id)).where(MediaJob.status.in_(active_values))
        )
        or 0
    )
