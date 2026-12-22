import asyncio
import os
from pathlib import Path
import subprocess
import time

from fastapi import UploadFile
from fastapi.testclient import TestClient
import httpx
import pytest

from app.api import media as media_api
from app.core.config import Settings, get_settings, resolve_executable
from app.main import app
from app.services import media_probe_service
from app.services.media_probe_service import (
    MediaProbeError,
    cleanup_stale_staging_dirs,
    probe_uploaded_media,
    validate_file_signature,
)


def _require_ffmpeg_and_ffprobe(settings: Settings) -> tuple[str, str]:
    ffmpeg_bin = resolve_executable(settings.ffmpeg_path)
    ffprobe_bin = resolve_executable(settings.ffprobe_path)
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("FFmpeg/FFprobe not available in local environment.")
    return ffmpeg_bin, ffprobe_bin


def _generate_sample_video(ffmpeg_bin: str, target_path: Path) -> bytes:
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=320x240:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-shortest",
            str(target_path),
        ],
        check=True,
        capture_output=True,
    )
    return target_path.read_bytes()


def _generate_sample_audio(ffmpeg_bin: str, target_path: Path) -> bytes:
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-ar",
            "44100",
            "-c:a",
            "pcm_s16le",
            str(target_path),
        ],
        check=True,
        capture_output=True,
    )
    return target_path.read_bytes()


def test_probe_valid_video_and_cleanup(tmp_path: Path):
    storage_dir = tmp_path / "storage"
    settings = Settings(storage_dir=storage_dir)
    ffmpeg_bin, _ = _require_ffmpeg_and_ffprobe(settings)
    video_bytes = _generate_sample_video(ffmpeg_bin, tmp_path / "sample.mp4")

    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/media/probe",
                files={"file": ("../../traversal/sample.mp4", video_bytes, "application/octet-stream")},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["filename"] == "sample.mp4"
    assert body["extension"] == ".mp4"
    assert body["media_kind"] == "video"
    assert "mp4" in body["format_name"]
    assert body["duration_seconds"] == pytest.approx(1.0, abs=0.25)
    assert body["file_size_bytes"] == len(video_bytes)
    assert body["video_codec"] == "h264"
    assert body["audio_codec"] == "aac"
    assert body["width"] == 320
    assert body["height"] == 240
    assert body["frame_rate"] == pytest.approx(30.0, abs=0.5)
    assert body["audio_sample_rate"] == 44100
    assert body["video_stream_count"] == 1
    assert body["audio_stream_count"] == 1
    assert body["total_stream_count"] == 2
    assert list(settings.temp_staging_dir.rglob("*")) == []
    assert str(tmp_path) not in str(body)


def test_probe_valid_audio_and_cleanup(tmp_path: Path):
    storage_dir = tmp_path / "storage"
    settings = Settings(storage_dir=storage_dir)
    ffmpeg_bin, _ = _require_ffmpeg_and_ffprobe(settings)
    audio_bytes = _generate_sample_audio(ffmpeg_bin, tmp_path / "tone.wav")

    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/media/probe",
                files={"file": ("tone.wav", audio_bytes, "audio/wav")},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["filename"] == "tone.wav"
    assert body["extension"] == ".wav"
    assert body["media_kind"] == "audio"
    assert body["format_name"] == "wav"
    assert body["duration_seconds"] == pytest.approx(1.0, abs=0.25)
    assert body["file_size_bytes"] == len(audio_bytes)
    assert body["video_codec"] is None
    assert body["audio_codec"] == "pcm_s16le"
    assert body["width"] is None
    assert body["height"] is None
    assert body["frame_rate"] is None
    assert body["audio_sample_rate"] == 44100
    assert body["video_stream_count"] == 0
    assert body["audio_stream_count"] == 1
    assert body["total_stream_count"] == 1
    assert list(settings.temp_staging_dir.rglob("*")) == []


def test_probe_rejects_unsupported_extension(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage")
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/media/probe",
                files={"file": ("script.txt", b"hello", "video/mp4")},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert list(settings.temp_staging_dir.rglob("*")) == []


def test_probe_rejects_empty_file_and_cleans_up(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage")
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/media/probe",
                files={"file": ("empty.mp4", b"", "video/mp4")},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert list(settings.temp_staging_dir.rglob("*")) == []


def test_oversized_content_length_rejected_before_multipart_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(
        storage_dir=tmp_path / "storage",
        max_upload_size_mb=1,
        multipart_overhead_bytes=4096,
    )
    endpoint_called = False

    async def spy_probe(*args, **kwargs):
        nonlocal endpoint_called
        endpoint_called = True
        raise AssertionError("Endpoint must not execute on oversized Content-Length")

    monkeypatch.setattr(media_api, "probe_uploaded_media", spy_probe)
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            oversized = b"A" * (1024 * 1024 + 8192)
            response = client.post(
                "/api/media/probe",
                headers={"Origin": "http://127.0.0.1:5173"},
                files={"file": ("big.txt", oversized, "text/plain")},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 413
    assert response.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"
    assert endpoint_called is False
    assert list(settings.temp_staging_dir.rglob("*")) == []


@pytest.mark.anyio
async def test_chunked_oversized_request_without_content_length_rejected_before_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(
        storage_dir=tmp_path / "storage",
        max_upload_size_mb=1,
        multipart_overhead_bytes=4096,
    )
    endpoint_called = False

    async def spy_probe(*args, **kwargs):
        nonlocal endpoint_called
        endpoint_called = True
        raise AssertionError("Endpoint must not execute on chunked oversized upload")

    monkeypatch.setattr(media_api, "probe_uploaded_media", spy_probe)
    app.dependency_overrides[get_settings] = lambda: settings

    boundary = "----mediflow-boundary"
    header_part = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="stream.mp4"\r\n'
        f"Content-Type: video/mp4\r\n\r\n"
    ).encode("utf-8")
    footer_part = f"\r\n--{boundary}--\r\n".encode("utf-8")

    async def body_stream():
        yield header_part
        # Stream chunks exceeding 1 MB + 4096 bytes without a Content-Length header
        chunk = b"\x00\x00\x00\x20ftypisom" + (b"B" * (256 * 1024 - 12))
        for _ in range(5):
            yield chunk
        yield footer_part

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/media/probe",
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                content=body_stream(),
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 413
    assert "exceeds maximum allowed size" in response.json()["detail"].lower()
    assert endpoint_called is False
    assert list(settings.temp_staging_dir.rglob("*")) == []


@pytest.mark.parametrize(
    "ext,prefix",
    [
        (".mp4", b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00"),
        (".mov", b"\x00\x00\x00\x14ftypqt  \x00\x00\x02\x00"),
        (".m4a", b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00"),
        (".webm", b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81"),
        (".mkv", b"\x1a\x45\xdf\xa3\xa3\x42\x86\x81"),
        (".wav", b"RIFF\x8a\xac\x00\x00WAVEfmt "),
        (".flac", b"fLaC\x00\x00\x00\x22"),
        (".ogg", b"OggS\x00\x02\x00\x00"),
        (".mp3", b"ID3\x04\x00\x00\x00\x00"),
        (".mp3", b"\xff\xfb\x90\x00\x00\x00\x00"),
        (".aac", b"\xff\xf1\x50\x40\x19\xbf\xfc"),
    ],
)
def test_validate_file_signature_accepts_valid_prefixes(ext: str, prefix: bytes):
    validate_file_signature(ext, prefix)


@pytest.mark.parametrize(
    "ext,bad_prefix",
    [
        (".mp4", b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n"),
        (".mp4", b"MZ\x90\x00\x03\x00\x00\x00"),
        (".webm", b"\x00\x00\x00\x20ftypisom"),
        (".wav", b"RIFF\x00\x00\x00\x00AVI "),
        (".flac", b"OggS\x00\x02"),
        (".ogg", b"fLaC\x00\x00"),
        (".mp3", b"plain-text-not-mp3"),
        (".aac", b"\xff\xfb\x90\x00\x00\x00\x00"),  # MPEG layer != 00 is not ADTS
    ],
)
def test_probe_rejects_mismatched_signature_before_ffprobe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ext: str, bad_prefix: bytes
):
    settings = Settings(storage_dir=tmp_path / "storage")
    ffprobe_called = False

    async def spy_ffprobe(*args, **kwargs):
        nonlocal ffprobe_called
        ffprobe_called = True
        return {}

    monkeypatch.setattr(media_probe_service, "_run_ffprobe", spy_ffprobe)
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/media/probe",
                files={"file": (f"fake{ext}", bad_prefix + b"\x00" * 64, "application/octet-stream")},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert "signature" in response.json()["detail"].lower()
    assert ffprobe_called is False
    assert list(settings.temp_staging_dir.rglob("*")) == []


def test_probe_rejects_corrupted_media_with_valid_prefix_and_cleans_up(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage")
    _require_ffmpeg_and_ffprobe(settings)
    corrupt_mp4 = b"\x00\x00\x00\x20ftypisom" + b"corrupt-payload-bytes" * 8

    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/media/probe",
                files={"file": ("corrupt.mp4", corrupt_mp4, "video/mp4")},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert list(settings.temp_staging_dir.rglob("*")) == []


@pytest.mark.anyio
async def test_probe_cleans_up_when_upload_close_raises_and_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(storage_dir=tmp_path / "storage", ffprobe_timeout_seconds=1.0)
    _require_ffmpeg_and_ffprobe(settings)

    class FailingCloseUpload(UploadFile):
        async def close(self) -> None:
            raise RuntimeError("Simulated close failure")

    async def timeout_ffprobe(*args, **kwargs):
        raise MediaProbeError("Media inspection timed out.", 504)

    monkeypatch.setattr(media_probe_service, "_run_ffprobe", timeout_ffprobe)

    import io
    upload = FailingCloseUpload(
        file=io.BytesIO(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128),
        filename="timeout.mp4",
    )

    with pytest.raises(MediaProbeError) as exc_info:
        await probe_uploaded_media(upload=upload, settings=settings)

    assert exc_info.value.status_code == 504
    assert list(settings.temp_staging_dir.rglob("*")) == []


@pytest.mark.anyio
async def test_ffprobe_cancellation_terminates_subprocess_and_cleans_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(storage_dir=tmp_path / "storage")
    _require_ffmpeg_and_ffprobe(settings)

    killed_pids: list[int] = []
    started = asyncio.Event()

    class HangingProcess:
        pid = 99999
        returncode = None

        async def communicate(self):
            started.set()
            await asyncio.sleep(10)
            return b"{}", b""

        def kill(self):
            killed_pids.append(self.pid)
            self.returncode = -9

        async def wait(self):
            return -9

    async def fake_exec(*args, **kwargs):
        return HangingProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    import io
    upload = UploadFile(
        file=io.BytesIO(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128),
        filename="cancel.mp4",
    )
    semaphore = asyncio.Semaphore(1)

    task = asyncio.create_task(
        probe_uploaded_media(upload=upload, settings=settings, ffprobe_semaphore=semaphore)
    )
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert killed_pids == [99999]
    assert semaphore._value == 1
    assert list(settings.temp_staging_dir.rglob("*")) == []


def test_startup_orphan_cleanup_only_deletes_stale_mediflow_dirs(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", staging_orphan_max_age_seconds=3600)
    staging_root = settings.temp_staging_dir
    staging_root.mkdir(parents=True, exist_ok=True)

    stale_dir = staging_root / "mfprobe_stale123"
    stale_dir.mkdir()
    (stale_dir / "leftover.mp4").write_bytes(b"old")

    fresh_dir = staging_root / "mfprobe_fresh456"
    fresh_dir.mkdir()
    (fresh_dir / "active.mp4").write_bytes(b"active")

    unrelated_dir = staging_root / "other_app_dir"
    unrelated_dir.mkdir()
    (unrelated_dir / "keep.txt").write_text("do not delete")

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("must survive")

    now = time.time()
    old_time = now - 7200
    os.utime(stale_dir, (old_time, old_time))
    os.utime(unrelated_dir, (old_time, old_time))
    os.utime(fresh_dir, (now - 10, now - 10))

    removed = cleanup_stale_staging_dirs(settings, now=now)

    assert removed == 1
    assert not stale_dir.exists()
    assert fresh_dir.exists()
    assert unrelated_dir.exists()
    assert outside_file.exists()
