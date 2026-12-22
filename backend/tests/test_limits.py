import asyncio
import io
from pathlib import Path

from fastapi import UploadFile
from fastapi.testclient import TestClient
import httpx
import pytest

from app.api.youtube import get_youtube_http_client
from app.core.config import Settings, get_settings
from app.core.limits import InMemoryRateLimiter
from app.main import app
from app.services import media_probe_service
from app.services.media_probe_service import MediaProbeError, probe_uploaded_media


@pytest.mark.anyio
async def test_ffprobe_semaphore_bounds_concurrency_and_releases_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(
        storage_dir=tmp_path / "storage",
        ffprobe_max_concurrent=1,
        ffprobe_queue_timeout_seconds=0.05,
        ffprobe_path="ffprobe",
    )
    monkeypatch.setattr(media_probe_service, "resolve_executable", lambda _: "ffprobe")

    entered = asyncio.Event()
    release_first = asyncio.Event()

    async def slow_then_fail(*args, **kwargs):
        entered.set()
        await release_first.wait()
        raise MediaProbeError("Simulated ffprobe failure", 400)

    monkeypatch.setattr(media_probe_service, "_run_ffprobe", slow_then_fail)

    semaphore = asyncio.Semaphore(1)
    upload1 = UploadFile(
        file=io.BytesIO(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 64),
        filename="first.mp4",
    )
    upload2 = UploadFile(
        file=io.BytesIO(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 64),
        filename="second.mp4",
    )

    task1 = asyncio.create_task(
        probe_uploaded_media(upload=upload1, settings=settings, ffprobe_semaphore=semaphore)
    )
    await entered.wait()

    # Second concurrent call exceeds ffprobe_queue_timeout_seconds and gets 429
    with pytest.raises(MediaProbeError) as exc2:
        await probe_uploaded_media(upload=upload2, settings=settings, ffprobe_semaphore=semaphore)
    assert exc2.value.status_code == 429

    # First call fails with 400 and must release semaphore back to 1
    release_first.set()
    with pytest.raises(MediaProbeError) as exc1:
        await task1
    assert exc1.value.status_code == 400
    assert semaphore._value == 1
    assert list(settings.temp_staging_dir.rglob("*")) == []


@pytest.mark.anyio
async def test_in_memory_rate_limiter_enforces_per_process_limit():
    limiter = InMemoryRateLimiter()

    ok1, _ = await limiter.check("media_probe:127.0.0.1", limit=2, window_seconds=60)
    ok2, _ = await limiter.check("media_probe:127.0.0.1", limit=2, window_seconds=60)
    blocked, retry_after = await limiter.check("media_probe:127.0.0.1", limit=2, window_seconds=60)

    assert ok1 is True
    assert ok2 is True
    assert blocked is False
    assert retry_after >= 1


def test_youtube_endpoint_returns_429_when_rate_limited(tmp_path: Path):
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"title": "OK"})

    async def override_client():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ) as client:
            yield client

    settings = Settings(
        storage_dir=tmp_path / "storage",
        rate_limit_enabled=True,
        rate_limit_window_seconds=60,
        rate_limit_youtube_max=2,
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_youtube_http_client] = override_client
    try:
        with TestClient(app) as client:
            # Reset in-memory limiter state for clean isolated check
            app.state._rate_limiter = InMemoryRateLimiter()
            r1 = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
            r2 = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
            r3 = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
    finally:
        app.dependency_overrides.clear()

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert "retry-after" in r3.headers
