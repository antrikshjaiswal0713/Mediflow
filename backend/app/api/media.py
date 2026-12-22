import asyncio
import math

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from app.core.config import Settings, get_settings
from app.core.limits import enforce_media_probe_rate_limit, get_ffprobe_semaphore
from app.schemas.media import MediaProbeResponse
from app.services.media_probe_service import MediaProbeError, probe_uploaded_media

router = APIRouter(prefix="/api/media", tags=["media"])


@router.post(
    "/probe",
    response_model=MediaProbeResponse,
    dependencies=[Depends(enforce_media_probe_rate_limit)],
)
async def probe_media_file(
    file: UploadFile = File(...),
    settings: Settings = Depends(get_settings),
    ffprobe_semaphore: asyncio.Semaphore = Depends(get_ffprobe_semaphore),
) -> MediaProbeResponse:
    """Inspect a locally uploaded media file via FFprobe without retaining the upload."""
    try:
        return await probe_uploaded_media(
            upload=file,
            settings=settings,
            ffprobe_semaphore=ffprobe_semaphore,
        )
    except MediaProbeError as exc:
        headers = None
        if exc.status_code == 429:
            retry_after = max(1, int(math.ceil(settings.ffprobe_queue_timeout_seconds)))
            headers = {"Retry-After": str(retry_after)}
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
            headers=headers,
        ) from exc
