import asyncio
import shutil
import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.core.limits import enforce_jobs_rate_limit
from app.core.security import (
    get_or_issue_client_token,
    resolve_existing_owner_hash,
    set_client_ownership_cookie,
    verify_csrf_origin,
)
from app.db.database import get_db_session, get_session_factory, session_scope
from app.models.job import JobStatus, utc_now
from app.schemas.job import JobListResponse, JobResponse
from app.services.job_service import (
    JobServiceError,
    build_intended_output_filename,
    cancel_owned_job_concurrent,
    create_job_record,
    ensure_output_tooling_ready,
    get_owned_job,
    job_to_response,
    list_owned_jobs,
    resolve_download_metadata,
    resolve_safe_output_file,
    stage_job_upload,
    validate_job_request_params,
)
from app.services.media_probe_service import MediaProbeError
from app.workers.job_worker import JobWorker, WorkerUnavailableError

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


def get_job_worker(request: Request) -> JobWorker:
    worker = getattr(request.app.state, "job_worker", None)
    if worker is None or not worker.is_accepting_admissions():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background job worker is not initialized.",
        )
    return worker


@router.post(
    "",
    response_model=JobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(verify_csrf_origin), Depends(enforce_jobs_rate_limit)],
)
async def create_media_job(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    output_format: str = Form(...),
    quality_preset: str | None = Form(None),
    authorization_confirmed: bool = Form(False),
    settings: Settings = Depends(get_settings),
    session_factory: sessionmaker[Session] = Depends(get_session_factory),
    worker: JobWorker = Depends(get_job_worker),
) -> JobResponse:
    """Validate and stage an authorized media upload, persist job row, and enqueue it."""
    try:
        (
            display_name,
            input_ext,
            input_media_kind,
            canonical_output_format,
            canonical_quality,
            output_ext,
        ) = validate_job_request_params(
            raw_filename=file.filename,
            output_format=output_format,
            quality_preset=quality_preset,
            authorization_confirmed=authorization_confirmed,
        )
        ensure_output_tooling_ready(canonical_output_format, settings)
    except (JobServiceError, MediaProbeError) as exc:
        await file.close()
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    try:
        reservation_id = await worker.try_reserve_admission()
    except WorkerUnavailableError as exc:
        await file.close()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background job worker is not accepting new jobs.",
        ) from exc

    if reservation_id is None:
        await file.close()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Pending job capacity is currently full. Please retry shortly.",
            headers={"Retry-After": "5"},
        )

    owner_token_hash, new_raw_token = get_or_issue_client_token(request, settings)
    job_id = str(uuid.uuid4())
    staged_dir = None

    try:
        try:
            staged_dir, relative_input_path, total_bytes = await stage_job_upload(
                upload=file,
                job_id=job_id,
                extension=input_ext,
                settings=settings,
            )
        except (JobServiceError, MediaProbeError) as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        intended_output = build_intended_output_filename(display_name, output_ext)

        def _persist_and_serialize() -> JobResponse:
            try:
                with session_scope(session_factory) as session:
                    job = create_job_record(
                        session,
                        job_id=job_id,
                        owner_token_hash=owner_token_hash,
                        media_kind=input_media_kind,
                        input_filename=display_name,
                        input_path=relative_input_path,
                        output_filename=intended_output,
                        input_size_bytes=total_bytes,
                        input_format=input_ext.lstrip("."),
                        output_format=canonical_output_format,
                        quality_preset=canonical_quality,
                        authorization_confirmed=True,
                        output_ttl_minutes=settings.job_output_ttl_minutes,
                    )
                    return job_to_response(job)
            except BaseException:
                if staged_dir is not None:
                    shutil.rmtree(staged_dir, ignore_errors=True)
                raise

        job_response = await asyncio.to_thread(_persist_and_serialize)
    finally:
        # Reservation stays held until SQLite commit finishes (or fails/cancels), then
        # is released synchronously so no pending capacity slot can leak.
        worker.release_admission(reservation_id)

    worker.notify_dispatcher()

    if new_raw_token is not None:
        set_client_ownership_cookie(response, new_raw_token, request, settings)

    return job_response


@router.get("", response_model=JobListResponse)
def list_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status_filter: JobStatus | None = Query(default=None, alias="status"),
    owner_token_hash: str | None = Depends(resolve_existing_owner_hash),
    session: Session = Depends(get_db_session),
) -> JobListResponse:
    """List jobs belonging exclusively to the current client cookie owner."""
    return list_owned_jobs(
        session,
        owner_token_hash,
        limit=limit,
        offset=offset,
        status_filter=status_filter,
    )


@router.get("/{job_id}", response_model=JobResponse)
def get_job_status(
    job_id: str,
    owner_token_hash: str | None = Depends(resolve_existing_owner_hash),
    session: Session = Depends(get_db_session),
) -> JobResponse:
    """Retrieve a single job scoped to the current client cookie owner."""
    try:
        job = get_owned_job(session, job_id, owner_token_hash)
        return job_to_response(job)
    except JobServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post(
    "/{job_id}/cancel",
    response_model=JobResponse,
    dependencies=[Depends(verify_csrf_origin)],
)
def cancel_job(
    job_id: str,
    owner_token_hash: str | None = Depends(resolve_existing_owner_hash),
    session_factory: sessionmaker[Session] = Depends(get_session_factory),
) -> JobResponse:
    """Cancel a queued or active job owned by the current client."""
    try:
        job = cancel_owned_job_concurrent(session_factory, job_id, owner_token_hash)
        return job_to_response(job)
    except JobServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _stream_file_chunks(file_path, chunk_size: int = 65536):
    with file_path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            yield chunk


@router.get("/{job_id}/download")
def download_job_output(
    job_id: str,
    owner_token_hash: str | None = Depends(resolve_existing_owner_hash),
    settings: Settings = Depends(get_settings),
    session_factory: sessionmaker[Session] = Depends(get_session_factory),
) -> StreamingResponse:
    """Stream verified converted output for a completed, non-expired, owner-verified job."""
    try:
        with session_scope(session_factory) as session:
            job = get_owned_job(session, job_id, owner_token_hash)
            job_status = job.status
            expires_at = job.expires_at
            relative_output_path = job.output_path
            safe_download_name, download_mime_type = resolve_download_metadata(
                job.output_format,
                job.input_filename,
            )
    except JobServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    if job_status == JobStatus.EXPIRED.value or utc_now() >= expires_at:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Converted output has expired.",
        )

    if job_status != JobStatus.COMPLETED.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Converted output is only available once the job is completed.",
        )

    output_file = resolve_safe_output_file(settings, relative_output_path)
    if output_file is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Converted output file is no longer available.",
        )

    file_size = output_file.stat().st_size
    headers = {
        "Content-Disposition": f'attachment; filename="{safe_download_name}"',
        "Content-Length": str(file_size),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return StreamingResponse(
        _stream_file_chunks(output_file),
        media_type=download_mime_type,
        headers=headers,
    )
