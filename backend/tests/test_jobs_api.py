from pathlib import Path
import subprocess
import tempfile
import time

from fastapi.testclient import TestClient
import pytest

from app.core.config import Settings, get_settings, resolve_executable
from app.main import app

VALID_MP4_HEADER = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128
VALID_MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x10" + b"\x00" * 128
TRUSTED_ORIGIN = "http://127.0.0.1:5173"


def _make_sample_mp4_bytes(duration: float = 0.5) -> bytes:
    ffmpeg_bin = resolve_executable("ffmpeg")
    if not ffmpeg_bin:
        pytest.skip("FFmpeg executable required for MP4 integration test.")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "sample.mp4"
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"testsrc=duration={duration}:size=160x120:rate=10",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:duration={duration}",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                "-shortest",
                str(out),
            ],
            check=True,
            capture_output=True,
        )
        return out.read_bytes()


def _wait_for_terminal(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/jobs/{job_id}")
        assert res.status_code == 200
        body = res.json()
        if body["status"] in {"completed", "failed", "cancelled", "expired"}:
            return body
        time.sleep(0.05)
    raise AssertionError("Job did not reach terminal state before timeout.")


def test_job_submission_status_listing_and_safe_fields(tmp_path: Path):
    mp4_bytes = _make_sample_mp4_bytes(duration=0.4)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        r1 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("../../traversal/first.mp4", mp4_bytes, "application/octet-stream")},
            data={
                "output_format": "MP4",
                "quality_preset": "Medium",
                "authorization_confirmed": "true",
            },
        )
        assert r1.status_code == 202
        job1 = r1.json()
        assert job1["input_filename"] == "first.mp4"
        assert job1["output_filename"] == "first_converted.mp4"
        assert job1["output_format"] == "MP4"
        assert job1["quality_preset"] == "Medium"
        assert job1["download_url"] is None

        # Ensure sensitive internal fields never leak
        serialized = str(job1)
        assert "owner_token_hash" not in serialized
        assert "input_path" not in serialized
        assert "output_path" not in serialized
        assert str(tmp_path) not in serialized

        r2 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("second.mp4", mp4_bytes, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "Low",
                "authorization_confirmed": "true",
            },
        )
        assert r2.status_code == 202
        job2 = r2.json()

        r3 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("third.mp4", mp4_bytes, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "High",
                "authorization_confirmed": "true",
            },
        )
        assert r3.status_code == 202
        job3 = r3.json()

        final1 = _wait_for_terminal(client, job1["id"])
        final2 = _wait_for_terminal(client, job2["id"])
        final3 = _wait_for_terminal(client, job3["id"])

        for finished in (final1, final2, final3):
            assert finished["status"] == "completed"
            assert finished["progress_percent"] == 100
            assert finished["download_url"] == f"/api/jobs/{finished['id']}/download"

        # Pagination & newest-first ordering
        page1 = client.get("/api/jobs?limit=2&offset=0").json()
        assert page1["summary"]["total"] == 3
        assert page1["summary"]["completed"] == 3
        assert page1["total_matching"] == 3
        assert len(page1["items"]) == 2
        assert page1["items"][0]["id"] == job3["id"]
        assert page1["items"][1]["id"] == job2["id"]

        page2 = client.get("/api/jobs?limit=2&offset=2").json()
        assert len(page2["items"]) == 1
        assert page2["items"][0]["id"] == job1["id"]


def test_job_creation_rejects_invalid_inputs_and_cleans_partials(tmp_path: Path):
    settings = Settings(
        storage_dir=tmp_path / "storage",
        max_upload_size_mb=1,
        multipart_overhead_bytes=4096,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        # Missing file
        r_missing = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r_missing.status_code == 422

        # Missing authorization confirmation
        r_no_auth = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("clip.mp4", VALID_MP4_HEADER, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "false"},
        )
        assert r_no_auth.status_code == 400

        # Unimplemented output formats remain disabled in M6.4.3
        for unsupported_out in ("MOV", "WebM", "WAV", "AAC"):
            r_bad_fmt = client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": ("clip.mp4", VALID_MP4_HEADER, "video/mp4")},
                data={
                    "output_format": unsupported_out,
                    "quality_preset": "High",
                    "authorization_confirmed": "true",
                },
            )
            assert r_bad_fmt.status_code == 400

        # Audio file into MP4 video output rejected
        r_audio_to_video = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("song.mp3", VALID_MP3_BYTES, "audio/mpeg")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r_audio_to_video.status_code == 400

        # Invalid quality preset
        r_bad_qual = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("clip.mp4", VALID_MP4_HEADER, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "Ultra", "authorization_confirmed": "true"},
        )
        assert r_bad_qual.status_code == 400

        # Empty file
        r_empty = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("empty.mp4", b"", "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r_empty.status_code == 400

        # Invalid media signature
        r_bad_sig = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("fake.mp4", b"plain-text-not-mp4" * 10, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r_bad_sig.status_code == 400

        # Oversized upload rejected by M5.1 middleware at 413
        oversized = b"\x00\x00\x00\x20ftypisom" + b"A" * (1024 * 1024 + 8192)
        r_over = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("huge.mp4", oversized, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r_over.status_code == 413

        assert list(settings.inputs_dir.rglob("*")) == []


def test_job_invalid_uuid_and_terminal_cancellation_conflict(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        assert client.get("/api/jobs/not-a-uuid").status_code == 400
        assert (
            client.post(
                "/api/jobs/not-a-uuid/cancel",
                headers={"Origin": TRUSTED_ORIGIN},
            ).status_code
            == 400
        )

        created = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("clip.mp4", VALID_MP4_HEADER, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "High",
                "authorization_confirmed": "true",
            },
        )
        assert created.status_code == 202
        job_id = created.json()["id"]

        final_job = _wait_for_terminal(client, job_id)
        assert final_job["status"] == "failed"
        assert final_job["error_code"] == "INVALID_MEDIA_CONTAINER"

        r_cancel_terminal = client.post(
            f"/api/jobs/{job_id}/cancel",
            headers={"Origin": TRUSTED_ORIGIN},
        )
        assert r_cancel_terminal.status_code == 409
