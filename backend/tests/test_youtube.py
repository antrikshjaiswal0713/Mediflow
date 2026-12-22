import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from app.api.youtube import get_youtube_http_client
from app.core.config import Settings, get_settings
from app.main import app


def _make_mock_client(handler):
    async def _override_client():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            yield client

    return _override_client


@pytest.mark.parametrize(
    "url,expected_id",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s", "dQw4w9WgXcQ"),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?si=test123", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/abcDEF_12-3", "abcDEF_12-3"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ],
)
def test_youtube_inspect_valid_urls(tmp_path: Path, url: str, expected_id: str):
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "title": "Sample Official Video",
                "author_name": "Mediflow Creator",
                "author_url": "https://www.youtube.com/@mediflow",
                "thumbnail_url": f"https://i.ytimg.com/vi/{expected_id}/hqdefault.jpg",
            },
        )

    app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path)
    app.dependency_overrides[get_youtube_http_client] = _make_mock_client(handler)
    try:
        with TestClient(app) as client:
            response = client.post("/api/youtube/inspect", json={"url": url})
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["video_id"] == expected_id
    assert body["title"] == "Sample Official Video"
    assert body["author_name"] == "Mediflow Creator"
    assert body["author_url"] == "https://www.youtube.com/@mediflow"
    assert body["thumbnail_url"] == f"https://i.ytimg.com/vi/{expected_id}/hqdefault.jpg"
    assert body["watch_url"] == f"https://www.youtube.com/watch?v={expected_id}"
    assert body["embed_url"] == f"https://www.youtube.com/embed/{expected_id}"
    assert body["metadata_status"] == "available"

    assert len(captured_requests) == 1
    assert captured_requests[0].url.host == "www.youtube.com"
    assert captured_requests[0].url.path == "/oembed"
    assert captured_requests[0].url.params["url"] == f"https://www.youtube.com/watch?v={expected_id}"


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=too_short",
        "https://youtu.be/bad!id12345",
        "not-a-valid-url",
        "ftp://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://user:pass@www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://@www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com:8443/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ#fragment",
        "https://www.youtube.com/watch?v=%64Qw4w9WgXcQ",
        "https://www.youtube.com/shorts/%64Qw4w9WgXcQ",
        "https://www.youtube.com/channel/UC1234567890",
        "https://youtu.be/dQw4w9WgXcQ/extra",
    ],
)
def test_youtube_inspect_rejects_invalid_urls_without_network_call(tmp_path: Path, bad_url: str):
    called = False

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path)
    app.dependency_overrides[get_youtube_http_client] = _make_mock_client(handler)
    try:
        with TestClient(app) as client:
            response = client.post("/api/youtube/inspect", json={"url": bad_url})
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert called is False


@pytest.mark.parametrize(
    "unsafe_author,unsafe_thumb",
    [
        ("javascript:alert(1)", "http://127.0.0.1:8000/img.jpg"),
        ("http://www.youtube.com/@creator", "data:text/html,<script>alert(1)</script>"),
        ("https://evil.example.com/@creator", "https://evil.example.com/thumb.jpg"),
        ("https://user:pass@www.youtube.com/@creator", "file:///etc/passwd"),
        ("https://www.youtube.com:8443/@creator", "https://i.ytimg.com:8443/vi/abc/hqdefault.jpg"),
    ],
)
def test_youtube_inspect_strips_unsafe_author_and_thumbnail_urls(
    tmp_path: Path, unsafe_author: str, unsafe_thumb: str
):
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "title": "Legit Title",
                "author_name": "Creator",
                "author_url": unsafe_author,
                "thumbnail_url": unsafe_thumb,
            },
        )

    app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path)
    app.dependency_overrides[get_youtube_http_client] = _make_mock_client(handler)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["metadata_status"] == "available"
    assert body["title"] == "Legit Title"
    assert body["author_url"] is None
    assert body["thumbnail_url"] is None


def test_youtube_inspect_handles_oembed_redirect_explicitly(tmp_path: Path):
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/"})

    app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path)
    app.dependency_overrides[get_youtube_http_client] = _make_mock_client(handler)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["metadata_status"] == "error"
    assert "redirect" in body["status_message"].lower()
    assert "302" in body["status_message"]
    assert body["title"] is None


def test_youtube_inspect_handles_oembed_unavailable(tmp_path: Path):
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not Found")

    app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path)
    app.dependency_overrides[get_youtube_http_client] = _make_mock_client(handler)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["video_id"] == "dQw4w9WgXcQ"
    assert body["metadata_status"] == "unavailable"
    assert body["title"] is None
    assert body["author_name"] is None
    assert body["thumbnail_url"] is None


def test_youtube_inspect_handles_oembed_restricted(tmp_path: Path):
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path)
    app.dependency_overrides[get_youtube_http_client] = _make_mock_client(handler)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["metadata_status"] == "restricted"
    assert body["title"] is None


def test_youtube_inspect_handles_oembed_timeout(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out", request=request)

    app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path)
    app.dependency_overrides[get_youtube_http_client] = _make_mock_client(handler)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["video_id"] == "dQw4w9WgXcQ"
    assert body["metadata_status"] == "timeout"
    assert body["title"] is None


def test_youtube_inspect_enforces_response_size_limit(tmp_path: Path):
    oversized = json.dumps({"title": "A" * 5000}).encode("utf-8")

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=oversized)

    settings = Settings(storage_dir=tmp_path, youtube_oembed_max_bytes=1024)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_youtube_http_client] = _make_mock_client(handler)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/youtube/inspect",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["metadata_status"] == "error"
    assert body["title"] is None
