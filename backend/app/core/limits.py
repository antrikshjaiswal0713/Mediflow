import asyncio
from collections import deque
import math
import time

from fastapi import Depends, HTTPException, Request, status

from app.core.config import Settings, get_settings

MAX_RATE_LIMIT_BUCKETS = 10000


class InMemoryRateLimiter:
    """
    Per-process sliding-window rate limiter intended for local development only.

    Note: Because state is stored in process memory, it does not coordinate across
    multiple worker processes or instances. Production deployments require a shared
    store (e.g., Redis) and/or reverse-proxy rate limiting.
    """

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    async def check(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds

        async with self._lock:
            if len(self._hits) > MAX_RATE_LIMIT_BUCKETS:
                stale_keys = [
                    existing_key
                    for existing_key, stamps in self._hits.items()
                    if not stamps or stamps[-1] <= cutoff
                ]
                for stale_key in stale_keys:
                    self._hits.pop(stale_key, None)

            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= limit:
                retry_after = max(1, int(math.ceil(bucket[0] + window_seconds - now)))
                return False, retry_after

            bucket.append(now)
            return True, 0


def _get_semaphore_store(request: Request, store_name: str) -> dict[int, asyncio.Semaphore]:
    store = getattr(request.app.state, store_name, None)
    if store is None:
        store = {}
        setattr(request.app.state, store_name, store)
    return store


def get_ffprobe_semaphore(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> asyncio.Semaphore:
    store = _get_semaphore_store(request, "_ffprobe_semaphores")
    limit = settings.ffprobe_max_concurrent
    semaphore = store.get(limit)
    if semaphore is None:
        semaphore = asyncio.Semaphore(limit)
        store[limit] = semaphore
    return semaphore


def get_youtube_semaphore(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> asyncio.Semaphore:
    store = _get_semaphore_store(request, "_youtube_semaphores")
    limit = settings.youtube_max_concurrent
    semaphore = store.get(limit)
    if semaphore is None:
        semaphore = asyncio.Semaphore(limit)
        store[limit] = semaphore
    return semaphore


def get_rate_limiter(request: Request) -> InMemoryRateLimiter:
    limiter = getattr(request.app.state, "_rate_limiter", None)
    if limiter is None:
        limiter = InMemoryRateLimiter()
        request.app.state._rate_limiter = limiter
    return limiter


async def _enforce_rate_limit(
    request: Request,
    bucket_prefix: str,
    limit: int,
    settings: Settings,
    limiter: InMemoryRateLimiter,
) -> None:
    if not settings.rate_limit_enabled:
        return

    client_host = request.client.host if request.client else "unknown"
    allowed, retry_after = await limiter.check(
        key=f"{bucket_prefix}:{client_host}",
        limit=limit,
        window_seconds=settings.rate_limit_window_seconds,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded for this endpoint. Please retry shortly.",
            headers={"Retry-After": str(retry_after)},
        )


async def enforce_media_probe_rate_limit(
    request: Request,
    settings: Settings = Depends(get_settings),
    limiter: InMemoryRateLimiter = Depends(get_rate_limiter),
) -> None:
    await _enforce_rate_limit(
        request=request,
        bucket_prefix="media_probe",
        limit=settings.rate_limit_media_probe_max,
        settings=settings,
        limiter=limiter,
    )


async def enforce_youtube_rate_limit(
    request: Request,
    settings: Settings = Depends(get_settings),
    limiter: InMemoryRateLimiter = Depends(get_rate_limiter),
) -> None:
    await _enforce_rate_limit(
        request=request,
        bucket_prefix="youtube_inspect",
        limit=settings.rate_limit_youtube_max,
        settings=settings,
        limiter=limiter,
    )


async def enforce_jobs_rate_limit(
    request: Request,
    settings: Settings = Depends(get_settings),
    limiter: InMemoryRateLimiter = Depends(get_rate_limiter),
) -> None:
    await _enforce_rate_limit(
        request=request,
        bucket_prefix="jobs_create",
        limit=settings.rate_limit_jobs_max,
        settings=settings,
        limiter=limiter,
    )
