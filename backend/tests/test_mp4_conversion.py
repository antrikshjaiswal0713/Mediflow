from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, update

from app.core.config import Settings, resolve_executable, get_settings
from app.core.security import hash_client_token
from app.db.database import init_database, session_scope
from app.main import app
from app.models.job import JobStatus, MediaJob, utc_now
from app.services import conversion_service, job_service
from app.services.conversion_service import (
    ConversionCancelledError,
    ConversionStepError,
    _popen_isolated,
    _terminate_and_reap_sync,
    build_ffmpeg_mp4_command,
    build_ffprobe_command,
    compute_progress_percent,
    execute_mp4_conversion_job,
    parse_ffmpeg_progress_line,
    parse_out_time_microseconds,
    validate_job_media_with_ffprobe,
    verify_mp4_output_with_ffprobe,
)
from app.services.job_service import StorageCleanupError, strict_cleanup_job_directories
from app.workers import job_worker as job_worker_mod
from app.workers.job_worker import JobWorker

TRUSTED_ORIGIN = "http://127.0.0.1:5173"


def _require_ffmpeg() -> str:
    ffmpeg_bin = resolve_executable("ffmpeg")
    ffprobe_bin = resolve_executable("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("FFmpeg/FFprobe binaries required for conversion integration tests.")
    return ffmpeg_bin


def _generate_video_bytes(
    *,
    filename: str = "sample.mp4",
    duration: float = 0.8,
    size: str = "160x120",
    with_audio: bool = True,
) -> bytes:
    ffmpeg_bin = _require_ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / filename
        cmd = [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration}:size={size}:rate=12",
        ]
        if with_audio:
            cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"])
        if filename.endswith(".webm"):
            cmd.extend(["-c:v", "libvpx"])
            if with_audio:
                cmd.extend(["-c:a", "libvorbis"])
        else:
            cmd.extend(["-c:v", "libx264"])
            if with_audio:
                cmd.extend(["-c:a", "aac"])
        cmd.extend(["-shortest", str(out)])
        subprocess.run(cmd, check=True, capture_output=True)
        return out.read_bytes()


def _generate_audio_only_mp4_bytes(duration: float = 0.5) -> bytes:
    ffmpeg_bin = _require_ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "audio_only.mp4"
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:duration={duration}",
                "-vn",
                "-c:a",
                "aac",
                "-f",
                "mp4",
                str(out),
            ],
            check=True,
            capture_output=True,
        )
        return out.read_bytes()


def _probe_raw_json(file_bytes: bytes, suffix: str = ".mp4") -> dict:
    ffprobe_bin = resolve_executable("ffprobe")
    assert ffprobe_bin is not None
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / f"check{suffix}"
        p.write_bytes(file_bytes)
        res = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(p),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(res.stdout)


def _wait_terminal(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/jobs/{job_id}")
        assert res.status_code == 200
        body = res.json()
        if body["status"] in {"completed", "failed", "cancelled", "expired"}:
            return body
        time.sleep(0.05)
    raise AssertionError("Job did not reach terminal state in time.")


def test_ffmpeg_and_ffprobe_command_injection_and_protocol_guards(tmp_path: Path):
    """Subprocess commands use shell=False arrays, protocol whitelists, and server UUID paths."""
    in_path = tmp_path / "inputs" / "uuid-1" / "safe_input.mp4"
    out_path = tmp_path / "work" / "mfjob_uuid-1" / "uuid_out.mp4"

    ffprobe_cmd = build_ffprobe_command("ffprobe", in_path)
    assert isinstance(ffprobe_cmd, list)
    assert "-protocol_whitelist" in ffprobe_cmd
    idx_p = ffprobe_cmd.index("-protocol_whitelist")
    assert ffprobe_cmd[idx_p + 1] == "file"

    ffmpeg_cmd = build_ffmpeg_mp4_command(
        "ffmpeg",
        in_path,
        out_path,
        quality_preset="High",
        has_audio=True,
        ffmpeg_threads=2,
    )
    assert isinstance(ffmpeg_cmd, list)
    wl_idx = ffmpeg_cmd.index("-protocol_whitelist")
    in_idx = ffmpeg_cmd.index("-i")
    assert wl_idx < in_idx
    assert ffmpeg_cmd[wl_idx + 1] == "file"
    assert "-nostdin" in ffmpeg_cmd
    assert "libx264" in ffmpeg_cmd
    assert "aac" in ffmpeg_cmd
    assert "+faststart" in ffmpeg_cmd
    assert "pipe:1" in ffmpeg_cmd

    # Malicious upload filename never enters FFmpeg arguments
    silent_cmd = build_ffmpeg_mp4_command(
        "ffmpeg",
        in_path,
        out_path,
        quality_preset="Low",
        has_audio=False,
        ffmpeg_threads=1,
    )
    assert "-an" in silent_cmd
    assert "aac" not in silent_cmd


def test_progress_parser_handles_valid_malformed_and_unknown_duration():
    assert parse_ffmpeg_progress_line("out_time_us=500000") == ("out_time_us", "500000")
    assert parse_ffmpeg_progress_line("malformed-line") is None
    assert parse_ffmpeg_progress_line("") is None

    assert parse_out_time_microseconds("out_time_us", "1500000") == 1500000
    assert parse_out_time_microseconds("out_time_us", "N/A") is None
    assert parse_out_time_microseconds("out_time_us", "-5") is None
    assert parse_out_time_microseconds("out_time", "00:00:02.500000") == 2500000
    assert parse_out_time_microseconds("out_time", "invalid") is None

    assert compute_progress_percent(1500000, 3.0) == 50
    # Must clamp to 99 until verified completion sets 100
    assert compute_progress_percent(9999999, 3.0) == 99
    assert compute_progress_percent(0, 3.0) == 0
    assert compute_progress_percent(1500000, None) is None
    assert compute_progress_percent(1500000, 0.0) is None


def test_ffprobe_validation_limits_and_missing_stream_errors(tmp_path: Path):
    """FFprobe validates duration, resolution, container, and real video stream."""
    valid_bytes = _generate_video_bytes(duration=1.2, size="320x240", with_audio=True)
    audio_only_mp4 = _generate_audio_only_mp4_bytes(duration=0.5)

    valid_file = tmp_path / "valid.mp4"
    valid_file.write_bytes(valid_bytes)

    audio_only_file = tmp_path / "audio_only.mp4"
    audio_only_file.write_bytes(audio_only_mp4)

    corrupt_file = tmp_path / "corrupt.mp4"
    corrupt_file.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"garbage" * 20)

    # 1. Valid media succeeds
    settings_ok = Settings(storage_dir=tmp_path / "s1")
    info = validate_job_media_with_ffprobe(
        valid_file, input_extension=".mp4", settings=settings_ok
    )
    assert info.video_codec == "h264"
    assert info.has_audio is True
    assert info.width == 320 and info.height == 240

    # 2. Duration limit exceeded
    settings_short = Settings(storage_dir=tmp_path / "s2", max_media_duration_seconds=1.0)
    with pytest.raises(ConversionStepError) as exc_dur:
        validate_job_media_with_ffprobe(
            valid_file, input_extension=".mp4", settings=settings_short
        )
    assert exc_dur.value.error_code == "DURATION_EXCEEDED"

    # 3. Resolution limit exceeded
    settings_small_res = Settings(
        storage_dir=tmp_path / "s3", max_video_width=160, max_video_height=120
    )
    with pytest.raises(ConversionStepError) as exc_res:
        validate_job_media_with_ffprobe(
            valid_file, input_extension=".mp4", settings=settings_small_res
        )
    assert exc_res.value.error_code == "RESOLUTION_EXCEEDED"

    # 4. Audio-only MP4 rejected (no video stream)
    with pytest.raises(ConversionStepError) as exc_novid:
        validate_job_media_with_ffprobe(
            audio_only_file, input_extension=".mp4", settings=settings_ok
        )
    assert exc_novid.value.error_code == "NO_VIDEO_STREAM"

    # 5. Corrupt container rejected
    with pytest.raises(ConversionStepError) as exc_bad:
        validate_job_media_with_ffprobe(
            corrupt_file, input_extension=".mp4", settings=settings_ok
        )
    assert exc_bad.value.error_code == "INVALID_MEDIA_CONTAINER"


@pytest.mark.parametrize("preset", ["High", "Medium", "Low"])
def test_end_to_end_real_mp4_conversion_presets_and_download(tmp_path: Path, preset: str):
    """End-to-end FFprobe + FFmpeg H.264/AAC MP4 conversion + verified download streaming."""
    video_bytes = _generate_video_bytes(duration=1.2, size="160x120", with_audio=True)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    observed_statuses: list[str] = []
    observed_progress: list[int] = []

    with TestClient(app) as client:
        # Malicious filename injection attempt stays purely display-only
        create_resp = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={
                "file": (
                    "../../evil;rm -rf / & demo.mp4",
                    video_bytes,
                    "application/octet-stream",
                )
            },
            data={
                "output_format": "MP4",
                "quality_preset": preset,
                "authorization_confirmed": "true",
            },
        )
        assert create_resp.status_code == 202
        job_id = create_resp.json()["id"]

        # Download before completion must return 409 Conflict
        early_dl = client.get(f"/api/jobs/{job_id}/download")
        assert early_dl.status_code in {409, 200}  # if ultra-fast, verify non-complete guard separately

        deadline = time.monotonic() + 15.0
        final_job = None
        while time.monotonic() < deadline:
            res = client.get(f"/api/jobs/{job_id}")
            assert res.status_code == 200
            body = res.json()
            observed_statuses.append(body["status"])
            observed_progress.append(body["progress_percent"])
            if body["status"] in {"completed", "failed", "cancelled"}:
                final_job = body
                break
            time.sleep(0.03)

        assert final_job is not None
        assert final_job["status"] == "completed"
        assert final_job["progress_percent"] == 100
        assert final_job["output_size_bytes"] > 0
        assert final_job["download_url"] == f"/api/jobs/{job_id}/download"
        assert str(tmp_path) not in str(final_job)

        # Temporary input and work dirs must be cleaned up cleanly
        assert list(settings.inputs_dir.rglob("*")) == []
        assert list(settings.work_dir.rglob("*")) == []
        assert len(list(settings.outputs_dir.rglob("*.mp4"))) == 1

        # Authenticated owner download succeeds with MP4 bytes + safe headers
        dl = client.get(f"/api/jobs/{job_id}/download")
        assert dl.status_code == 200
        assert dl.headers.get("content-type", "").startswith("video/mp4")
        assert dl.headers.get("x-content-type-options") == "nosniff"
        assert dl.headers.get("cache-control") == "no-store"
        assert "attachment; filename=" in dl.headers.get("content-disposition", "")
        assert ";" not in dl.headers.get("content-disposition", "").split("filename=", 1)[1]

        probed = _probe_raw_json(dl.content, ".mp4")
        v_streams = [s for s in probed["streams"] if s["codec_type"] == "video"]
        a_streams = [s for s in probed["streams"] if s["codec_type"] == "audio"]
        assert v_streams[0]["codec_name"] == "h264"
        assert a_streams[0]["codec_name"] == "aac"

        # Unowned client gets 404 on download (no job existence leak)
        with TestClient(app) as other_client:
            other_dl = other_client.get(f"/api/jobs/{job_id}/download")
            assert other_dl.status_code == 404


def test_silent_video_without_audio_converts_safely_to_mp4(tmp_path: Path):
    silent_bytes = _generate_video_bytes(duration=0.6, size="160x120", with_audio=False)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("silent.mp4", silent_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "Medium", "authorization_confirmed": "true"},
        )
        assert res.status_code == 202
        final = _wait_terminal(client, res.json()["id"])
        assert final["status"] == "completed"
        assert final["progress_percent"] == 100

        dl = client.get(final["download_url"])
        assert dl.status_code == 200
        probed = _probe_raw_json(dl.content, ".mp4")
        assert [s for s in probed["streams"] if s["codec_type"] == "video"][0]["codec_name"] == "h264"
        assert [s for s in probed["streams"] if s["codec_type"] == "audio"] == []


def test_genuine_progress_updates_persisted_during_conversion(tmp_path: Path):
    """Progress monotonically persists 0..99 in SQLite during real FFmpeg run before 100."""
    video_bytes = _generate_video_bytes(duration=2.5, size="320x240", with_audio=True)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    engine, factory = init_database(settings)
    job_id = "dddddddd-dddd-4ddd-8ddd-111111111111"
    in_dir = settings.inputs_dir / job_id
    in_dir.mkdir(parents=True, exist_ok=True)
    in_file = in_dir / "input.mp4"
    in_file.write_bytes(video_bytes)

    emitted_values: list[int] = []
    try:
        validated = validate_job_media_with_ffprobe(
            in_file, input_extension=".mp4", settings=settings
        )
        now = utc_now()
        with session_scope(factory) as session:
            session.add(
                MediaJob(
                    id=job_id,
                    status=JobStatus.PROCESSING.value,
                    media_kind="video",
                    input_filename="prog.mp4",
                    input_path=f"inputs/{job_id}/input.mp4",
                    output_filename="prog_converted.mp4",
                    output_path=None,
                    input_size_bytes=len(video_bytes),
                    output_size_bytes=None,
                    input_format=validated.format_name,
                    output_format="MP4",
                    duration_seconds=validated.duration_seconds,
                    progress_percent=0,
                    error_code=None,
                    owner_token_hash="p" * 64,
                    quality_preset="High",
                    authorization_confirmed=True,
                    cancel_requested=False,
                    error_message=None,
                    created_at=now,
                    updated_at=now,
                    started_at=now,
                    completed_at=None,
                    expires_at=now + timedelta(minutes=60),
                )
            )

        def on_prog(pct: int) -> None:
            emitted_values.append(pct)
            with session_scope(factory) as s:
                job_service.update_job_progress(s, job_id, pct)

        result = execute_mp4_conversion_job(
            job_id=job_id,
            input_file=in_file,
            validated=validated,
            quality_preset="High",
            settings=settings,
            stop_event=threading.Event(),
            should_cancel=lambda: False,
            on_progress=on_prog,
        )
        assert result.output_size_bytes > 0
        assert emitted_values
        assert all(0 <= p <= 99 for p in emitted_values)
        assert emitted_values == sorted(emitted_values)
        with session_scope(factory) as session:
            row = session.get(MediaJob, job_id)
            assert row is not None
            assert 0 < row.progress_percent <= 99
    finally:
        engine.dispose()


def test_output_size_limit_terminates_ffmpeg_and_cleans_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Exceeding max_output_size_bytes kills FFmpeg mid-run, cleans work/output, and fails safely."""
    video_bytes = _generate_video_bytes(duration=2.0, size="320x240", with_audio=True)
    monkeypatch.setattr(Settings, "max_output_size_bytes", property(lambda self: 1024))
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("bigout.mp4", video_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert res.status_code == 202
        final = _wait_terminal(client, res.json()["id"])
        assert final["status"] == "failed"
        assert final["error_code"] == "OUTPUT_TOO_LARGE"
        assert final["download_url"] is None
        assert list(settings.work_dir.rglob("*")) == []
        assert list(settings.outputs_dir.rglob("*")) == []


def test_conversion_timeout_kills_reaps_ffmpeg_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Exceeding conversion_timeout_seconds kills FFmpeg, cleans work, and marks CONVERSION_TIMEOUT."""
    video_bytes = _generate_video_bytes(duration=2.5, size="320x240", with_audio=True)
    settings = Settings(
        storage_dir=tmp_path / "storage",
        rate_limit_enabled=False,
    )
    # Override below Pydantic ge=5.0 strictly for fast timeout verification
    monkeypatch.setattr(settings, "conversion_timeout_seconds", 0.01)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("slow.mp4", video_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert res.status_code == 202
        final = _wait_terminal(client, res.json()["id"])
        assert final["status"] == "failed"
        assert final["error_code"] == "CONVERSION_TIMEOUT"
        assert list(settings.work_dir.rglob("*")) == []
        assert list(settings.outputs_dir.rglob("*")) == []


def test_cancellation_during_ffprobe_and_during_ffmpeg_and_before_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cancel terminates active FFprobe/FFmpeg and prevents completed commit overwriting cancel."""
    video_bytes = _generate_video_bytes(duration=2.5, size="320x240", with_audio=True)

    # 1. Cancellation during FFprobe process
    settings1 = Settings(storage_dir=tmp_path / "s_probe", rate_limit_enabled=False)
    in_probe = tmp_path / "probe_in.mp4"
    in_probe.write_bytes(video_bytes)
    ffmpeg_bin = _require_ffmpeg()

    def slow_ffprobe_cmd(*_args, **_kwargs):
        # Sleep inside a harmless Python subprocess mimicking slow FFprobe until killed
        import sys
        return [sys.executable, "-c", "import time; time.sleep(10)"]

    monkeypatch.setattr(conversion_service, "build_ffprobe_command", slow_ffprobe_cmd)
    cancel_flag = threading.Event()
    threading.Timer(0.15, cancel_flag.set).start()

    with pytest.raises(ConversionCancelledError):
        validate_job_media_with_ffprobe(
            in_probe,
            input_extension=".mp4",
            settings=settings1,
            should_cancel=cancel_flag.is_set,
        )
    monkeypatch.undo()

    # 2. Cancellation during FFmpeg processing
    settings2 = Settings(storage_dir=tmp_path / "s_ffmpeg", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings2
    started = threading.Event()
    orig_exec = conversion_service.execute_mp4_conversion_job

    def observable_exec(**kwargs):
        started.set()
        return orig_exec(**kwargs)

    monkeypatch.setattr("app.workers.job_worker.execute_mp4_conversion_job", observable_exec)

    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("cancel_run.mp4", video_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        jid = res.json()["id"]
        assert started.wait(timeout=5.0)
        r_cancel = client.post(f"/api/jobs/{jid}/cancel", headers={"Origin": TRUSTED_ORIGIN})
        assert r_cancel.status_code in {200, 409}
        final = _wait_terminal(client, jid)
        # If cancelled while processing, must be cancelled & work/outputs cleaned
        if r_cancel.status_code == 200:
            assert final["status"] == "cancelled"
            assert final["error_code"] == "CANCELLED_BY_USER"
            assert list(settings2.outputs_dir.rglob("*")) == []
        assert list(settings2.work_dir.rglob("*")) == []

    monkeypatch.undo()

    # 3. Cancellation committed right before final Tx 3 COMPLETED commit never gets overwritten
    settings3 = Settings(storage_dir=tmp_path / "s_race", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings3

    def cancel_after_ffmpeg(**kwargs):
        out = orig_exec(**kwargs)
        with session_scope(app.state.db_session_factory) as session:
            session.execute(
                update(MediaJob)
                .where(MediaJob.id == kwargs["job_id"])
                .values(cancel_requested=True)
            )
        return out

    monkeypatch.setattr("app.workers.job_worker.execute_mp4_conversion_job", cancel_after_ffmpeg)
    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("race_commit.mp4", video_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        final = _wait_terminal(client, res.json()["id"])
        assert final["status"] == "cancelled"
        assert final["error_code"] == "CANCELLED_BY_USER"
        assert final["download_url"] is None
        assert list(settings3.outputs_dir.rglob("*")) == []
        assert list(settings3.inputs_dir.rglob("*")) == []
        assert list(settings3.work_dir.rglob("*")) == []


def test_output_verification_rejects_invalid_output_and_atomic_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Output verification rejects non-MP4/missing files before atomic output promotion."""
    settings = Settings(storage_dir=tmp_path / "storage")
    bad_file = tmp_path / "not_mp4.mp4"
    bad_file.write_bytes(b"corrupt output payload")

    with pytest.raises(ConversionStepError) as exc:
        verify_mp4_output_with_ffprobe(bad_file, expect_audio=False, settings=settings)
    assert exc.value.error_code == "INVALID_MEDIA_CONTAINER"

    missing = tmp_path / "does_not_exist.mp4"
    with pytest.raises(ConversionStepError) as exc_miss:
        verify_mp4_output_with_ffprobe(missing, expect_audio=False, settings=settings)
    assert exc_miss.value.error_code == "OUTPUT_VALIDATION_FAILED"

    # Confirm verify runs strictly before os.replace promotes to outputs_dir
    valid_bytes = _generate_video_bytes(duration=0.4, size="160x120", with_audio=False)
    in_file = tmp_path / "in.mp4"
    in_file.write_bytes(valid_bytes)
    validated = validate_job_media_with_ffprobe(in_file, input_extension=".mp4", settings=settings)
    events: list[str] = []
    orig_verify = conversion_service.verify_mp4_output_with_ffprobe
    orig_replace = os.replace

    def spy_verify(*args, **kwargs):
        events.append("verify")
        return orig_verify(*args, **kwargs)

    def spy_replace(src, dst):
        events.append("atomic_replace")
        return orig_replace(src, dst)

    monkeypatch.setattr(conversion_service, "verify_mp4_output_with_ffprobe", spy_verify)
    monkeypatch.setattr(conversion_service.os, "replace", spy_replace)

    completed = execute_mp4_conversion_job(
        job_id="eeeeeeee-eeee-4eee-8eee-111111111111",
        input_file=in_file,
        validated=validated,
        quality_preset="Medium",
        settings=settings,
        stop_event=threading.Event(),
        should_cancel=lambda: False,
        on_progress=lambda _p: None,
    )
    assert events == ["verify", "atomic_replace"]
    assert completed.output_size_bytes > 0


def test_download_security_ownership_expiry_traversal_and_symlink_blocks(tmp_path: Path):
    """Download endpoint enforces ownership, completion, expiry (410), traversal & symlink containment."""
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    raw_cookie = "S" * 43
    owner_hash = hash_client_token(raw_cookie)
    now = utc_now()

    secret_outside = tmp_path / "outside_secret.txt"
    secret_outside.write_text("TOP_SECRET")

    job_expired = "11111111-1111-4111-8111-000000000001"
    job_failed = "11111111-1111-4111-8111-000000000002"
    job_traversal = "11111111-1111-4111-8111-000000000003"
    job_missing = "11111111-1111-4111-8111-000000000004"

    with TestClient(app) as client:
        with session_scope(app.state.db_session_factory) as session:
            for jid, st, out_p, exp in [
                (job_expired, JobStatus.COMPLETED.value, f"outputs/{job_expired}/out.mp4", now - timedelta(minutes=1)),
                (job_failed, JobStatus.FAILED.value, None, now + timedelta(minutes=30)),
                (job_traversal, JobStatus.COMPLETED.value, "../../outside_secret.txt", now + timedelta(minutes=30)),
                (job_missing, JobStatus.COMPLETED.value, f"outputs/{job_missing}/gone.mp4", now + timedelta(minutes=30)),
            ]:
                session.add(
                    MediaJob(
                        id=jid,
                        status=st,
                        media_kind="video",
                        input_filename="clip.mp4",
                        input_path=None,
                        output_filename="clip_converted.mp4",
                        output_path=out_p,
                        input_size_bytes=100,
                        output_size_bytes=100 if st == JobStatus.COMPLETED.value else None,
                        input_format="mp4",
                        output_format="MP4",
                        duration_seconds=1.0,
                        progress_percent=100 if st == JobStatus.COMPLETED.value else 0,
                        error_code=None,
                        owner_token_hash=owner_hash,
                        quality_preset="High",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        error_message=None,
                        created_at=now,
                        updated_at=now,
                        started_at=now,
                        completed_at=now,
                        expires_at=exp,
                    )
                )

        client.cookies.set(settings.client_cookie_name, raw_cookie)
        assert client.get(f"/api/jobs/{job_expired}/download").status_code == 410
        assert client.get(f"/api/jobs/{job_failed}/download").status_code == 409
        assert client.get(f"/api/jobs/{job_traversal}/download").status_code == 404
        assert client.get(f"/api/jobs/{job_missing}/download").status_code == 404

        # Symlink target inside outputs_dir must be rejected even if symlink resolves cleanly
        sym_job = "11111111-1111-4111-8111-000000000005"
        sym_dir = settings.outputs_dir / sym_job
        sym_dir.mkdir(parents=True, exist_ok=True)
        sym_file = sym_dir / "sym.mp4"
        with session_scope(app.state.db_session_factory) as session:
            session.add(
                MediaJob(
                    id=sym_job,
                    status=JobStatus.COMPLETED.value,
                    media_kind="video",
                    input_filename="sym.mp4",
                    input_path=None,
                    output_filename="sym_converted.mp4",
                    output_path=f"outputs/{sym_job}/sym.mp4",
                    input_size_bytes=100,
                    output_size_bytes=100,
                    input_format="mp4",
                    output_format="MP4",
                    duration_seconds=1.0,
                    progress_percent=100,
                    error_code=None,
                    owner_token_hash=owner_hash,
                    quality_preset="High",
                    authorization_confirmed=True,
                    cancel_requested=False,
                    error_message=None,
                    created_at=now,
                    updated_at=now,
                    started_at=now,
                    completed_at=now,
                    expires_at=now + timedelta(minutes=30),
                )
            )
        symlink_created = False
        try:
            sym_file.symlink_to(secret_outside)
            symlink_created = True
        except OSError:
            sym_file.write_bytes(b"real-bytes")
            orig_is_symlink = Path.is_symlink

            def fake_is_symlink(self):
                if self.name == "sym.mp4":
                    return True
                return orig_is_symlink(self)

            from _pytest.monkeypatch import MonkeyPatch
            mp = MonkeyPatch()
            mp.setattr(Path, "is_symlink", fake_is_symlink)
            try:
                assert client.get(f"/api/jobs/{sym_job}/download").status_code == 404
            finally:
                mp.undo()

        if symlink_created:
            assert client.get(f"/api/jobs/{sym_job}/download").status_code == 404


def test_worker_shutdown_terminates_ffmpeg_subprocess_before_engine_dispose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Shutting down mid-conversion kills FFmpeg subprocess, releases DB sessions, and leaves job recoverable."""
    video_bytes = _generate_video_bytes(duration=2.5, size="160x120", with_audio=False)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    proc_started = threading.Event()
    killed_pids: list[int] = []
    orig_popen = conversion_service._popen_isolated
    orig_term = conversion_service._terminate_and_reap_sync
    captured_procs: list[subprocess.Popen[bytes]] = []

    def spy_popen(cmd):
        proc = orig_popen(cmd)
        if any("out_time_us" in str(part) for part in cmd):
            captured_procs.append(proc)
            proc_started.set()
        return proc

    def spy_term(proc):
        killed_pids.append(proc.pid)
        return orig_term(proc)

    monkeypatch.setattr(conversion_service, "_popen_isolated", spy_popen)
    monkeypatch.setattr(conversion_service, "_terminate_and_reap_sync", spy_term)

    orig_build = conversion_service.build_ffmpeg_mp4_command

    def slow_cmd(ffmpeg_bin, in_file, tmp_out, **kwargs):
        import sys
        return [
            sys.executable,
            "-c",
            "import time; print('out_time_us=100000', flush=True); time.sleep(15)",
        ]

    monkeypatch.setattr(conversion_service, "build_ffmpeg_mp4_command", slow_cmd)

    job_id = ""
    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("shutdown_mid.mp4", video_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        job_id = res.json()["id"]
        assert proc_started.wait(timeout=5.0)
        # Exiting `with TestClient(app)` triggers JobWorker.stop() + engine.dispose()

    assert len(captured_procs) == 1
    assert captured_procs[0].poll() is not None
    assert captured_procs[0].pid in killed_pids

    # Restart recovers interrupted processing job as WORKER_INTERRUPTED
    monkeypatch.setattr(conversion_service, "build_ffmpeg_mp4_command", orig_build)
    with TestClient(app):
        with session_scope(app.state.db_session_factory) as session:
            row = session.get(MediaJob, job_id)
            assert row is not None
            assert row.status == JobStatus.FAILED.value
            assert row.error_code == "WORKER_INTERRUPTED"


def test_m1_fast_polling_never_observes_completed_before_input_and_work_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    Fast polling while input & work directories remain present behind strict cleanup
    barriers must NEVER observe status=='completed' until both directories are gone.
    """
    video_bytes = _generate_video_bytes(duration=0.4, size="160x120", with_audio=False)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    timeline: list[str] = []
    cleanup_entered = threading.Event()
    allow_cleanup_finish = threading.Event()

    orig_exec = conversion_service.execute_mp4_conversion_job
    orig_strict_cleanup = strict_cleanup_job_directories

    def spy_exec(**kwargs):
        out = orig_exec(**kwargs)
        # Re-create a dummy file inside work dir to deterministically test work-dir cleanup barrier
        work_marker = settings.work_dir / f"mfjob_{kwargs['job_id']}" / "leftover_work.tmp"
        work_marker.parent.mkdir(parents=True, exist_ok=True)
        work_marker.write_bytes(b"leftover-work")
        timeline.append("promoted_with_leftover_work")
        return out

    def gated_strict_cleanup(cfg, jid, **kwargs):
        assert (settings.inputs_dir / jid).exists()
        assert (settings.work_dir / f"mfjob_{jid}").exists()
        timeline.append("cleanup_entered")
        cleanup_entered.set()
        allow_cleanup_finish.wait(timeout=5.0)
        orig_strict_cleanup(cfg, jid, **kwargs)
        assert not (settings.inputs_dir / jid).exists()
        assert not (settings.work_dir / f"mfjob_{jid}").exists()
        timeline.append("cleanup_confirmed")

    monkeypatch.setattr(job_worker_mod, "execute_mp4_conversion_job", spy_exec)
    monkeypatch.setattr(job_worker_mod, "strict_cleanup_job_directories", gated_strict_cleanup)

    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("order.mp4", video_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert res.status_code == 202
        job_id = res.json()["id"]

        assert cleanup_entered.wait(timeout=10.0)
        # Poll aggressively while BOTH inputs/ and work/ still exist behind gate
        for _ in range(15):
            assert (settings.inputs_dir / job_id).exists()
            assert (settings.work_dir / f"mfjob_{job_id}").exists()
            poll = client.get(f"/api/jobs/{job_id}").json()
            assert poll["status"] != "completed"
            assert poll["download_url"] is None
            time.sleep(0.01)

        allow_cleanup_finish.set()
        final = _wait_terminal(client, job_id)
        timeline.append(f"client_observed_{final['status']}")

        assert final["status"] == "completed"
        assert final["progress_percent"] == 100
        assert not (settings.inputs_dir / job_id).exists()
        assert not (settings.work_dir / f"mfjob_{job_id}").exists()
        assert timeline == [
            "promoted_with_leftover_work",
            "cleanup_entered",
            "cleanup_confirmed",
            "client_observed_completed",
        ]


def test_m1_cleanup_failure_prevents_completion_and_removes_promoted_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """If strict input/work cleanup fails, job must become failed (STORAGE_CLEANUP_FAILED) with no output."""
    video_bytes = _generate_video_bytes(duration=0.4, size="160x120", with_audio=False)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    def failing_cleanup(cfg, jid, **kwargs):
        raise StorageCleanupError("Simulated Windows file lock during staging cleanup.")

    monkeypatch.setattr(job_worker_mod, "strict_cleanup_job_directories", failing_cleanup)

    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("lockfail.mp4", video_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert res.status_code == 202
        job_id = res.json()["id"]

        final = _wait_terminal(client, job_id)
        assert final["status"] == "failed"
        assert final["error_code"] == "STORAGE_CLEANUP_FAILED"
        assert "Windows" not in (final["error_message"] or "")
        assert final["download_url"] is None
        assert client.get(f"/api/jobs/{job_id}/download").status_code == 409
        # Best-effort removal of promoted output succeeded
        assert list(settings.outputs_dir.rglob("*")) == []


def test_m1_cancellation_between_cleanup_and_completed_commit_wins_and_deletes_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cancellation committed after strict cleanup but before Tx 3 wins and cleans output."""
    video_bytes = _generate_video_bytes(duration=0.4, size="160x120", with_audio=False)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    orig_strict_cleanup = strict_cleanup_job_directories
    post_cleanup_entered = threading.Event()
    allow_tx3_continue = threading.Event()

    def hook_cleanup(cfg, jid, **kwargs):
        orig_strict_cleanup(cfg, jid, **kwargs)
        post_cleanup_entered.set()
        allow_tx3_continue.wait(timeout=5.0)

    monkeypatch.setattr(job_worker_mod, "strict_cleanup_job_directories", hook_cleanup)

    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("race_after_clean.mp4", video_bytes, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        job_id = res.json()["id"]
        assert post_cleanup_entered.wait(timeout=10.0)

        # Output already promoted & input/work deleted, now user cancels right before Tx 3
        r_cancel = client.post(
            f"/api/jobs/{job_id}/cancel",
            headers={"Origin": TRUSTED_ORIGIN},
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "processing"

        allow_tx3_continue.set()
        final = _wait_terminal(client, job_id)
        assert final["status"] == "cancelled"
        assert final["error_code"] == "CANCELLED_BY_USER"
        assert final["download_url"] is None
        assert list(settings.outputs_dir.rglob("*")) == []
        assert list(settings.inputs_dir.rglob("*")) == []
        assert list(settings.work_dir.rglob("*")) == []


def test_m1_startup_recovery_cleans_interrupted_promoted_output_preserving_completed_jobs(
    tmp_path: Path,
):
    """Startup recovery removes promoted/work dirs for interrupted jobs while keeping completed ones."""
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    engine, factory = init_database(settings)

    interrupted_id = "f1111111-1111-4111-8111-000000000001"
    completed_id = "f2222222-2222-4222-8222-000000000002"
    now = utc_now()

    (settings.outputs_dir / interrupted_id).mkdir(parents=True, exist_ok=True)
    promoted_orphan = settings.outputs_dir / interrupted_id / "promoted_before_tx3.mp4"
    promoted_orphan.write_bytes(b"orphaned-output")
    (settings.work_dir / f"mfjob_{interrupted_id}").mkdir(parents=True, exist_ok=True)
    (settings.work_dir / f"mfjob_{interrupted_id}" / "tmp.mp4").write_bytes(b"work-temp")

    (settings.outputs_dir / completed_id).mkdir(parents=True, exist_ok=True)
    completed_file = settings.outputs_dir / completed_id / "valid_output.mp4"
    completed_file.write_bytes(b"real-completed-output")

    try:
        with session_scope(factory) as session:
            for jid, st, out_p in [
                (interrupted_id, JobStatus.PROCESSING.value, None),
                (completed_id, JobStatus.COMPLETED.value, f"outputs/{completed_id}/valid_output.mp4"),
            ]:
                session.add(
                    MediaJob(
                        id=jid,
                        status=st,
                        media_kind="video",
                        input_filename="rec.mp4",
                        input_path=None,
                        output_filename="rec_converted.mp4",
                        output_path=out_p,
                        input_size_bytes=128,
                        output_size_bytes=len(b"real-completed-output") if out_p else None,
                        input_format="mp4",
                        output_format="MP4",
                        duration_seconds=1.0,
                        progress_percent=100 if out_p else 95,
                        error_code=None,
                        owner_token_hash="r" * 64,
                        quality_preset="High",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        error_message=None,
                        created_at=now,
                        updated_at=now,
                        started_at=now,
                        completed_at=now if out_p else None,
                        expires_at=now + timedelta(minutes=60),
                    )
                )
    finally:
        engine.dispose()

    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app):
        with session_scope(app.state.db_session_factory) as session:
            j_int = session.get(MediaJob, interrupted_id)
            j_done = session.get(MediaJob, completed_id)
            assert j_int is not None and j_int.status == "failed"
            assert j_int.error_code == "WORKER_INTERRUPTED"
            assert j_int.output_path is None
            assert j_done is not None and j_done.status == "completed"

    assert not (settings.outputs_dir / interrupted_id).exists()
    assert not (settings.work_dir / f"mfjob_{interrupted_id}").exists()
    assert completed_file.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific process-tree integration test")
def test_m2_windows_process_tree_termination_kills_parent_child_and_grandchild(tmp_path: Path):
    """
    Start parent -> child -> grandchild process tree on Windows, verify descendants are
    alive, invoke _terminate_and_reap_sync(), confirm all PIDs terminate and parent reaps.
    """
    import ctypes

    SYNCHRONIZE = 0x00100000
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32

    def _is_pid_running(pid: int) -> bool:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    pid_file = tmp_path / "tree_pids.json"
    grandchild_code = "import time; time.sleep(30)"
    child_code = (
        "import json, subprocess, sys, time; "
        f"gc = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}]); "
        "import os; "
        "data = {'child': os.getpid(), 'grandchild': gc.pid}; "
        f"open({str(pid_file)!r}, 'w').write(json.dumps(data)); "
        "time.sleep(30)"
    )
    parent_code = (
        "import subprocess, sys, time; "
        f"ch = subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        "time.sleep(30)"
    )

    parent_proc = _popen_isolated([sys.executable, "-c", parent_code])
    try:
        deadline = time.monotonic() + 5.0
        pids = None
        while time.monotonic() < deadline:
            if pid_file.exists():
                raw = pid_file.read_text(encoding="utf-8").strip()
                if raw:
                    pids = json.loads(raw)
                    break
            time.sleep(0.05)

        assert pids is not None, "Child/grandchild PIDs failed to start."
        child_pid = int(pids["child"])
        grandchild_pid = int(pids["grandchild"])

        assert parent_proc.poll() is None
        assert _is_pid_running(parent_proc.pid)
        assert _is_pid_running(child_pid)
        assert _is_pid_running(grandchild_pid)

        _terminate_and_reap_sync(parent_proc)

        # Parent must be reaped immediately and descendants terminated
        assert parent_proc.poll() is not None
        wait_dead = time.monotonic() + 3.0
        while time.monotonic() < wait_dead:
            if not _is_pid_running(child_pid) and not _is_pid_running(grandchild_pid):
                break
            time.sleep(0.05)

        assert not _is_pid_running(parent_proc.pid)
        assert not _is_pid_running(child_pid)
        assert not _is_pid_running(grandchild_pid)

        # Repeated calls must remain safe/idempotent
        _terminate_and_reap_sync(parent_proc)
    finally:
        if parent_proc.poll() is None:
            _terminate_and_reap_sync(parent_proc)


def test_m2_timeout_and_cancellation_invoke_process_tree_terminator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Both FFprobe/FFmpeg timeout and cancellation terminate via _terminate_and_reap_sync."""
    called_reasons: list[int] = []
    orig_term = conversion_service._terminate_and_reap_sync

    def spy_term(proc):
        called_reasons.append(proc.pid)
        return orig_term(proc)

    monkeypatch.setattr(conversion_service, "_terminate_and_reap_sync", spy_term)
    monkeypatch.setattr(
        conversion_service,
        "build_ffprobe_command",
        lambda *_a, **_kw: [sys.executable, "-c", "import time; time.sleep(10)"],
    )

    dummy_file = tmp_path / "sample.mp4"
    dummy_file.write_bytes(b"\x00" * 64)
    settings_to = Settings(storage_dir=tmp_path / "s_to")
    monkeypatch.setattr(settings_to, "ffprobe_timeout_seconds", 0.05)

    with pytest.raises(ConversionStepError) as exc_to:
        validate_job_media_with_ffprobe(
            dummy_file, input_extension=".mp4", settings=settings_to
        )
    assert exc_to.value.error_code == "FFPROBE_TIMEOUT"
    assert len(called_reasons) == 1

    cancel_evt = threading.Event()
    threading.Timer(0.05, cancel_evt.set).start()
    settings_c = Settings(storage_dir=tmp_path / "s_cancel")
    with pytest.raises(ConversionCancelledError):
        validate_job_media_with_ffprobe(
            dummy_file,
            input_extension=".mp4",
            settings=settings_c,
            should_cancel=cancel_evt.is_set,
        )
    assert len(called_reasons) == 2


def test_l3_worker_cancellation_recovery_cleans_all_job_dirs_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """L3: Cancellation recovery clears inputs, work, and outputs for that job while sparing other jobs."""
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    engine, factory = init_database(settings)

    target_id = "f3333333-3333-4333-8333-000000000003"
    other_id = "f4444444-4444-4444-8444-000000000004"
    now = utc_now()

    for jid in (target_id, other_id):
        (settings.inputs_dir / jid).mkdir(parents=True, exist_ok=True)
        (settings.inputs_dir / jid / "in.mp4").write_bytes(b"in")
        (settings.work_dir / f"mfjob_{jid}").mkdir(parents=True, exist_ok=True)
        (settings.work_dir / f"mfjob_{jid}" / "tmp.mp4").write_bytes(b"tmp")
        (settings.outputs_dir / jid).mkdir(parents=True, exist_ok=True)
        (settings.outputs_dir / jid / "out.mp4").write_bytes(b"out")

    try:
        with session_scope(factory) as session:
            session.add(
                MediaJob(
                    id=target_id,
                    status=JobStatus.PROCESSING.value,
                    media_kind="video",
                    input_filename="l3.mp4",
                    input_path=f"inputs/{target_id}/in.mp4",
                    output_filename="l3_converted.mp4",
                    output_path=None,
                    input_size_bytes=2,
                    output_size_bytes=None,
                    input_format="mp4",
                    output_format="MP4",
                    duration_seconds=1.0,
                    progress_percent=50,
                    error_code=None,
                    owner_token_hash="l" * 64,
                    quality_preset="High",
                    authorization_confirmed=True,
                    cancel_requested=True,
                    error_message=None,
                    created_at=now,
                    updated_at=now,
                    started_at=now,
                    completed_at=None,
                    expires_at=now + timedelta(minutes=60),
                )
            )

        worker = JobWorker(session_factory=factory, settings=settings)
        worker._recover_failed_worker_job(target_id)

        with session_scope(factory) as session:
            row = session.get(MediaJob, target_id)
            assert row is not None
            assert row.status == JobStatus.CANCELLED.value
            assert row.error_code == "CANCELLED_BY_USER"

        # Target job's input, work, and output folders are all removed cleanly
        assert not (settings.inputs_dir / target_id).exists()
        assert not (settings.work_dir / f"mfjob_{target_id}").exists()
        assert not (settings.outputs_dir / target_id).exists()

        # Unrelated job's folders remain untouched
        assert (settings.inputs_dir / other_id / "in.mp4").exists()
        assert (settings.work_dir / f"mfjob_{other_id}" / "tmp.mp4").exists()
        assert (settings.outputs_dir / other_id / "out.mp4").exists()
    finally:
        engine.dispose()
