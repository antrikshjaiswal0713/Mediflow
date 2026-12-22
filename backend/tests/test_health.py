from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import app


def test_health_endpoint_reports_capabilities_without_paths(tmp_path: Path):
    custom_settings = Settings(storage_dir=tmp_path / "storage")
    app.dependency_overrides[get_settings] = lambda: custom_settings
    try:
        with TestClient(app) as client:
            response = client.get("/api/health")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["service"] == "Mediflow Backend"
    assert "capabilities" in body
    assert body["capabilities"]["youtube_oembed"] is True
    assert body["capabilities"]["max_upload_mb"] == 200
    assert isinstance(body["capabilities"]["ffmpeg"], bool)
    assert isinstance(body["capabilities"]["ffprobe"], bool)
    assert "conversion_formats" in body["capabilities"]
    if body["capabilities"]["ffmpeg"] and body["capabilities"]["ffprobe"]:
        assert body["capabilities"]["conversion_formats"] == {"video": ["MP4"], "audio": []}

    serialized = str(body)
    assert str(tmp_path) not in serialized
    assert "storage" not in serialized


def test_health_handles_missing_optional_tools_gracefully(tmp_path: Path):
    custom_settings = Settings(
        storage_dir=tmp_path / "storage",
        ffmpeg_path="nonexistent-ffmpeg-binary-12345",
        ffprobe_path="nonexistent-ffprobe-binary-12345",
    )
    app.dependency_overrides[get_settings] = lambda: custom_settings
    try:
        with TestClient(app) as client:
            response = client.get("/api/health")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["capabilities"]["ffmpeg"] is False
    assert body["capabilities"]["ffprobe"] is False
    assert body["capabilities"]["conversion_formats"] == {"video": [], "audio": []}
