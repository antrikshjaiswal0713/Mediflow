import asyncio
from collections.abc import AsyncIterator
import math

import httpx
from fastapi import APIRouter, Depends, HTTPException, status

from app.core.config import Settings, get_settings
from app.core.limits import enforce_youtube_rate_limit, get_youtube_semaphore
from app.schemas.youtube import YouTubeInspectRequest, YouTubeInspectResponse
from app.services.youtube_service import (
    YouTubeURLValidationError,
    fetch_youtube_oembed,
    parse_youtube_url,
)

router = APIRouter(prefix="/api/youtube", tags=["youtube"])


async def get_youtube_http_client(
    settings: Settings = Depends(get_settings),
) -> AsyncIterator[httpx.AsyncClient]:
    """Provide a bounded, redirect-disabled HTTP client for official YouTube oEmbed requests."""
    async with httpx.AsyncClient(
        timeout=settings.youtube_oembed_timeout_seconds,
        follow_redirects=False,
    ) as client:
        yield client


@router.post(
    "/inspect",
    response_model=YouTubeInspectResponse,
    dependencies=[Depends(enforce_youtube_rate_limit)],
)
async def inspect_youtube_url(
    payload: YouTubeInspectRequest,
    settings: Settings = Depends(get_settings),
    client: httpx.AsyncClient = Depends(get_youtube_http_client),
    semaphore: asyncio.Semaphore = Depends(get_youtube_semaphore),
) -> YouTubeInspectResponse:
    """Validate a YouTube URL and retrieve permitted public metadata via YouTube oEmbed."""
    try:
        target = parse_youtube_url(payload.url)
    except YouTubeURLValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    acquired = False
    try:
        await asyncio.wait_for(
            semaphore.acquire(),
            timeout=settings.youtube_queue_timeout_seconds,
        )
        acquired = True
    except TimeoutError as exc:
        retry_after = max(1, int(math.ceil(settings.youtube_queue_timeout_seconds)))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="YouTube metadata inspection capacity is currently busy. Please retry shortly.",
            headers={"Retry-After": str(retry_after)},
        ) from exc

    try:
        return await fetch_youtube_oembed(target=target, settings=settings, client=client)
    finally:
        if acquired:
            semaphore.release()
