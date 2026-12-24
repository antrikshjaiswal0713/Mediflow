from datetime import timedelta
from pathlib import Path
import sqlite3
import subprocess

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from app.core import config as config_mod
from app.core.config import Settings, _cached_ffmpeg_capabilities, get_settings, get_tooling_readiness, resolve_executable
from app.db.database import init_database, session_scope
from app.main import app
from app.models.job import JobStatus, MediaJob, utc_now
from app.services.job_service import (
    JobServiceError,
    build_intended_output_filename,
    get_default_quality_preset,
    get_output_format_metadata,
    normalize_output_format,
    normalize_quality_preset,
    resolve_download_metadata,
    validate_job_request_params,
)

TRUSTED_ORIGIN = "http://127.0.0.1:5173"
VALID_MP4_HEADER = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128
VALID_MP3_HEADER = b"ID3\x04\x00\x00\x00\x00\x00\x10" + b"\x00" * 128
VALID_WAV_HEADER = b"RIFF\x24\x00\x00\x00WAVE" + b"\x00" * 128


@pytest.fixture(autouse=True)
def clear_ffmpeg_capability_cache():
    _cached_ffmpeg_capabilities.cache_clear()
    yield
    _cached_ffmpeg_capabilities.cache_clear()


# ---------------------------------------------------------------------------
# 1. Capability Detection Tests
# ---------------------------------------------------------------------------


def test_audio_capability_detection_with_real_ffmpeg(tmp_path: Path):
    ffmpeg_bin = resolve_executable("ffmpeg")
    ffprobe_bin = resolve_executable("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("FFmpeg and FFprobe required to verify real encoder/muxer probing.")

    settings = Settings(storage_dir=tmp_path / "storage")
    readiness = get_tooling_readiness(settings)
    assert readiness["ffmpeg"] is True
    assert readiness["ffprobe"] is True

    audio_caps = readiness["audio_encoders"]
    assert isinstance(audio_caps, dict)
    assert audio_caps["mp3"]["encoder"] == "libmp3lame"
    assert audio_caps["mp3"]["muxer"] == "mp3"
    assert audio_caps["mp3"]["encoder_available"] is True
    assert audio_caps["mp3"]["muxer_available"] is True
    assert audio_caps["mp3"]["ffprobe_available"] is True
    assert audio_caps["mp3"]["ready"] is True
    assert audio_caps["mp3"]["conversion_implemented"] is True

    assert audio_caps["wav"]["encoder"] == "pcm_s16le"
    assert audio_caps["wav"]["muxer"] == "wav"
    assert audio_caps["wav"]["encoder_available"] is True
    assert audio_caps["wav"]["muxer_available"] is True
    assert audio_caps["wav"]["ffprobe_available"] is True
    assert audio_caps["wav"]["ready"] is True
    assert audio_caps["wav"]["conversion_implemented"] is False


def test_audio_capability_detection_distinguishes_missing_encoder_and_muxer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        config_mod,
        "resolve_executable",
        lambda cmd: f"/fake/{cmd}" if cmd in {"ffmpeg", "ffprobe"} else None,
    )

    def _mock_run_factory(encoders_stdout: str, muxers_stdout: str):
        def _fake_run(cmd, **_kwargs):
            flag = cmd[-1]
            stdout = encoders_stdout if flag == "-encoders" else muxers_stdout
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        return _fake_run

    # Encoder missing: muxers present, libmp3lame and pcm_s16le absent
    monkeypatch.setattr(
        subprocess,
        "run",
        _mock_run_factory(
            " V....D libx264\n A....D aac\n",
            "  E  mp4\n  E  mp3\n  E  wav\n",
        ),
    )
    settings = Settings(storage_dir=tmp_path / "storage")
    caps_no_enc = get_tooling_readiness(settings)
    assert caps_no_enc["mp4_conversion"] is True
    assert caps_no_enc["audio_encoders"]["mp3"]["encoder_available"] is False
    assert caps_no_enc["audio_encoders"]["mp3"]["muxer_available"] is True
    assert caps_no_enc["audio_encoders"]["mp3"]["ready"] is False
    assert caps_no_enc["audio_encoders"]["wav"]["encoder_available"] is False
    assert caps_no_enc["audio_encoders"]["wav"]["muxer_available"] is True
    assert caps_no_enc["audio_encoders"]["wav"]["ready"] is False

    _cached_ffmpeg_capabilities.cache_clear()

    # Muxer missing: encoders present, mp3 and wav muxers absent
    monkeypatch.setattr(
        subprocess,
        "run",
        _mock_run_factory(
            " V....D libx264\n A....D aac\n A....D libmp3lame\n A....D pcm_s16le\n",
            "  E  mp4\n",
        ),
    )
    caps_no_mux = get_tooling_readiness(settings)
    assert caps_no_mux["audio_encoders"]["mp3"]["encoder_available"] is True
    assert caps_no_mux["audio_encoders"]["mp3"]["muxer_available"] is False
    assert caps_no_mux["audio_encoders"]["mp3"]["ready"] is False
    assert caps_no_mux["audio_encoders"]["wav"]["encoder_available"] is True
    assert caps_no_mux["audio_encoders"]["wav"]["muxer_available"] is False
    assert caps_no_mux["audio_encoders"]["wav"]["ready"] is False


def test_audio_capability_requires_ffprobe_and_handles_timeouts_and_caching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    call_count = 0

    def _fake_run_ok(cmd, **_kwargs):
        nonlocal call_count
        call_count += 1
        if cmd[-1] == "-encoders":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=" V....D libx264\n A....D aac\n A....D libmp3lame\n A....D pcm_s16le\n",
                stderr="",
            )
        return subprocess.CompletedProcess(
            cmd, 0, stdout="  E  mp4\n  E  mp3\n  E  wav\n", stderr=""
        )

    monkeypatch.setattr(
        config_mod,
        "resolve_executable",
        lambda cmd: "/fake/ffmpeg" if cmd == "ffmpeg" else None,
    )
    monkeypatch.setattr(subprocess, "run", _fake_run_ok)

    settings = Settings(storage_dir=tmp_path / "storage", ffprobe_path="missing-ffprobe")
    r1 = get_tooling_readiness(settings)
    r2 = get_tooling_readiness(settings)

    # Cached probe runs only once (-encoders + -muxers = 2 subprocess calls total across repeated readiness checks)
    assert call_count == 2
    assert r1["ffprobe"] is False
    assert r1["audio_encoders"]["mp3"]["encoder_available"] is True
    assert r1["audio_encoders"]["mp3"]["ready"] is False
    assert r1["audio_encoders"]["wav"]["ready"] is False
    assert r2["audio_encoders"]["mp3"]["ready"] is False

    # Health check must keep conversion_formats.audio == [] when FFprobe is missing,
    # even if libmp3lame encoder is present on host FFmpeg.
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            health_missing_probe = client.get("/api/health").json()
    finally:
        app.dependency_overrides.clear()
    assert health_missing_probe["capabilities"]["conversion_formats"] == {"video": [], "audio": []}
    assert health_missing_probe["capabilities"]["audio_capabilities"]["mp3"]["ready"] is False
    assert health_missing_probe["capabilities"]["audio_capabilities"]["mp3"]["conversion_implemented"] is True

    # Timeout and failure handling
    _cached_ffmpeg_capabilities.cache_clear()
    monkeypatch.setattr(
        config_mod,
        "resolve_executable",
        lambda cmd: f"/fake/{cmd}",
    )

    def _timeout_run(cmd, **_kwargs):
        raise subprocess.TimeoutExpired(cmd, 5.0)

    monkeypatch.setattr(subprocess, "run", _timeout_run)
    app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path / "s2")
    try:
        with TestClient(app) as client:
            res = client.get("/api/health")
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 200
    body = res.json()
    assert body["capabilities"]["conversion_formats"] == {"video": [], "audio": []}
    assert body["capabilities"]["audio_capabilities"]["mp3"]["ready"] is False
    assert body["capabilities"]["audio_capabilities"]["wav"]["ready"] is False

    # Non-zero exit code and OSError also degrade safely
    for exc_or_rc in (OSError("spawn failed"), subprocess.CompletedProcess(["ffmpeg"], 1, "", "err")):
        _cached_ffmpeg_capabilities.cache_clear()
        if isinstance(exc_or_rc, BaseException):
            monkeypatch.setattr(subprocess, "run", lambda *_a, e=exc_or_rc, **_kw: (_ for _ in ()).throw(e))
        else:
            monkeypatch.setattr(subprocess, "run", lambda *_a, r=exc_or_rc, **_kw: r)
        app.dependency_overrides[get_settings] = lambda: Settings(storage_dir=tmp_path / "s3")
        try:
            with TestClient(app) as client:
                err_res = client.get("/api/health")
        finally:
            app.dependency_overrides.clear()
        assert err_res.status_code == 200
        err_caps = err_res.json()["capabilities"]
        assert err_caps["audio_capabilities"]["mp3"]["ready"] is False
        assert err_caps["audio_capabilities"]["wav"]["ready"] is False


def test_health_reports_mp3_ready_and_never_advertises_wav_in_m643(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage")
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            res = client.get("/api/health")
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 200
    caps = res.json()["capabilities"]
    if caps["ffmpeg"] and caps["ffprobe"]:
        assert caps["conversion_formats"]["audio"] == ["MP3"]
    else:
        assert caps["conversion_formats"]["audio"] == []
    assert "WAV" not in caps["conversion_formats"]["audio"]
    assert "AAC" not in caps["conversion_formats"]["audio"]
    assert caps["audio_capabilities"]["mp3"]["conversion_implemented"] is True
    assert caps["audio_capabilities"]["wav"]["conversion_implemented"] is False


# ---------------------------------------------------------------------------
# 2. Output Metadata & Download Tests
# ---------------------------------------------------------------------------


def test_centralized_output_format_metadata_and_safe_filenames():
    mp4 = get_output_format_metadata("mp4")
    assert (mp4.canonical_format, mp4.extension, mp4.mime_type, mp4.conversion_implemented) == (
        "MP4",
        ".mp4",
        "video/mp4",
        True,
    )

    mp3 = get_output_format_metadata("MP3")
    assert (mp3.canonical_format, mp3.extension, mp3.mime_type, mp3.conversion_implemented) == (
        "MP3",
        ".mp3",
        "audio/mpeg",
        True,
    )

    wav = get_output_format_metadata("  wav ")
    assert (wav.canonical_format, wav.extension, wav.mime_type, wav.conversion_implemented) == (
        "WAV",
        ".wav",
        "audio/wav",
        False,
    )

    with pytest.raises(JobServiceError) as bad_fmt:
        get_output_format_metadata("AAC")
    assert bad_fmt.value.status_code == 400

    assert build_intended_output_filename("../../nested/my clip?.mp4", ".mp3") == "my_clip_converted.mp3"
    assert resolve_download_metadata("MP3", "podcast.mp4") == ("podcast_converted.mp3", "audio/mpeg")
    assert resolve_download_metadata("WAV", "voice.ogg", require_implemented=False) == (
        "voice_converted.wav",
        "audio/wav",
    )
    with pytest.raises(JobServiceError):
        resolve_download_metadata("WAV", "voice.ogg", require_implemented=True)
    assert resolve_download_metadata("MP4", "clip.mov") == ("clip_converted.mp4", "video/mp4")


def test_dynamic_download_serves_mp3_and_wav_metadata_and_enforces_security_guards(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    engine, factory = init_database(settings)
    raw_token = "T" * 40
    from app.core.security import hash_client_token

    owner_hash = hash_client_token(raw_token)
    now = utc_now()

    mp3_id = "aaaaaaaa-1111-4111-8111-000000000001"
    wav_id = "bbbbbbbb-2222-4222-8222-000000000002"
    incomplete_mp3_id = "cccccccc-3333-4333-8333-000000000003"
    traversal_id = "dddddddd-4444-4444-8444-000000000004"
    bad_fmt_id = "eeeeeeee-5555-4555-8555-000000000005"
    symlink_id = "ffffffff-6666-4666-8666-000000000006"

    (settings.outputs_dir / mp3_id).mkdir(parents=True, exist_ok=True)
    (settings.outputs_dir / mp3_id / "out.mp3").write_bytes(b"ID3mp3payload")
    (settings.outputs_dir / wav_id).mkdir(parents=True, exist_ok=True)
    (settings.outputs_dir / wav_id / "out.wav").write_bytes(b"RIFF....WAVEpayload")
    (settings.outputs_dir / bad_fmt_id).mkdir(parents=True, exist_ok=True)
    (settings.outputs_dir / bad_fmt_id / "out.bin").write_bytes(b"binary")
    secret_target = tmp_path / "secret.txt"
    secret_target.write_text("do-not-leak", encoding="utf-8")
    (settings.outputs_dir / symlink_id).mkdir(parents=True, exist_ok=True)
    symlink_created = False
    try:
        (settings.outputs_dir / symlink_id / "out.mp3").symlink_to(secret_target)
        symlink_created = True
    except OSError:
        symlink_created = False

    try:
        with session_scope(factory) as session:
            session.add_all(
                [
                    MediaJob(
                        id=mp3_id,
                        status=JobStatus.COMPLETED.value,
                        media_kind="video",
                        input_filename="track_video.mp4",
                        input_path=None,
                        output_filename="track_video_converted.mp3",
                        output_path=f"outputs/{mp3_id}/out.mp3",
                        input_size_bytes=512,
                        output_size_bytes=13,
                        input_format="mp4",
                        output_format="MP3",
                        duration_seconds=1.0,
                        progress_percent=100,
                        owner_token_hash=owner_hash,
                        quality_preset="Medium",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                        completed_at=now,
                        expires_at=now + timedelta(minutes=60),
                    ),
                    MediaJob(
                        id=wav_id,
                        status=JobStatus.COMPLETED.value,
                        media_kind="audio",
                        input_filename="master.flac",
                        input_path=None,
                        output_filename="master_converted.wav",
                        output_path=f"outputs/{wav_id}/out.wav",
                        input_size_bytes=512,
                        output_size_bytes=19,
                        input_format="flac",
                        output_format="WAV",
                        duration_seconds=1.0,
                        progress_percent=100,
                        owner_token_hash=owner_hash,
                        quality_preset="High",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                        completed_at=now,
                        expires_at=now + timedelta(minutes=60),
                    ),
                    MediaJob(
                        id=incomplete_mp3_id,
                        status=JobStatus.PROCESSING.value,
                        media_kind="audio",
                        input_filename="pending.mp3",
                        input_path=f"inputs/{incomplete_mp3_id}/in.mp3",
                        output_filename="pending_converted.mp3",
                        output_path=None,
                        input_size_bytes=512,
                        input_format="mp3",
                        output_format="MP3",
                        progress_percent=40,
                        owner_token_hash=owner_hash,
                        quality_preset="Medium",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                        expires_at=now + timedelta(minutes=60),
                    ),
                    MediaJob(
                        id=traversal_id,
                        status=JobStatus.COMPLETED.value,
                        media_kind="audio",
                        input_filename="escape.mp3",
                        input_path=None,
                        output_filename="escape_converted.mp3",
                        output_path="../../etc/passwd",
                        input_size_bytes=512,
                        output_size_bytes=10,
                        input_format="mp3",
                        output_format="MP3",
                        progress_percent=100,
                        owner_token_hash=owner_hash,
                        quality_preset="Medium",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                        completed_at=now,
                        expires_at=now + timedelta(minutes=60),
                    ),
                    MediaJob(
                        id=bad_fmt_id,
                        status=JobStatus.COMPLETED.value,
                        media_kind="audio",
                        input_filename="bad.mp3",
                        input_path=None,
                        output_filename="bad_converted.mp3",
                        output_path=f"outputs/{bad_fmt_id}/out.bin",
                        input_size_bytes=512,
                        output_size_bytes=6,
                        input_format="mp3",
                        output_format="EXE",
                        progress_percent=100,
                        owner_token_hash=owner_hash,
                        quality_preset="High",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                        completed_at=now,
                        expires_at=now + timedelta(minutes=60),
                    ),
                    MediaJob(
                        id=symlink_id,
                        status=JobStatus.COMPLETED.value,
                        media_kind="audio",
                        input_filename="sym.mp3",
                        input_path=None,
                        output_filename="sym_converted.mp3",
                        output_path=f"outputs/{symlink_id}/out.mp3",
                        input_size_bytes=512,
                        output_size_bytes=11,
                        input_format="mp3",
                        output_format="MP3",
                        progress_percent=100,
                        owner_token_hash=owner_hash,
                        quality_preset="Medium",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                        completed_at=now,
                        expires_at=now + timedelta(minutes=60),
                    ),
                ]
            )
    finally:
        engine.dispose()

    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as client:
        client.cookies.set(settings.client_cookie_name, raw_token)

        dl_mp3 = client.get(f"/api/jobs/{mp3_id}/download")
        assert dl_mp3.status_code == 200
        assert dl_mp3.headers["content-type"].startswith("audio/mpeg")
        assert 'filename="track_video_converted.mp3"' in dl_mp3.headers["content-disposition"]
        assert dl_mp3.headers["x-content-type-options"] == "nosniff"
        assert dl_mp3.headers["cache-control"] == "no-store"
        assert dl_mp3.content == b"ID3mp3payload"

        # Unimplemented format (WAV) must not advertise download_url or allow download
        wav_status = client.get(f"/api/jobs/{wav_id}").json()
        assert wav_status["download_url"] is None
        dl_wav = client.get(f"/api/jobs/{wav_id}/download")
        assert dl_wav.status_code == 400

        # Non-completed jobs must not allow downloads or advertise download_url
        status_incomplete = client.get(f"/api/jobs/{incomplete_mp3_id}").json()
        assert status_incomplete["download_url"] is None
        assert client.get(f"/api/jobs/{incomplete_mp3_id}/download").status_code == 409

        # Path traversal, unsupported format, and symlinked outputs are rejected
        assert client.get(f"/api/jobs/{traversal_id}/download").status_code == 404
        assert client.get(f"/api/jobs/{bad_fmt_id}/download").status_code == 400
        if symlink_created:
            assert client.get(f"/api/jobs/{symlink_id}/download").status_code == 404


# ---------------------------------------------------------------------------
# 3. Format-Aware Quality Defaults & Schema Constraint Preservation
# ---------------------------------------------------------------------------


def test_format_aware_quality_defaults_and_sqlite_constraints(tmp_path: Path):
    assert get_default_quality_preset("MP4") == "High"
    assert get_default_quality_preset("MP3") == "Medium"
    assert get_default_quality_preset("WAV") == "High"

    assert normalize_quality_preset(None, output_format="MP4") == "High"
    assert normalize_quality_preset(None, output_format="MP3") == "Medium"
    assert normalize_quality_preset(None, output_format="WAV") == "High"

    # Explicit overrides preserved across all formats (High, Medium, Low)
    for fmt in ("MP4", "MP3", "WAV"):
        for preset in ("High", "Medium", "Low"):
            assert normalize_quality_preset(preset.lower(), output_format=fmt) == preset
            _, _, _, _, chosen_q, _ = validate_job_request_params(
                raw_filename="clip.mp4",
                output_format=fmt,
                quality_preset=preset,
                authorization_confirmed=True,
                require_implemented=False,
            )
            assert chosen_q == preset

    # Explicit blank/unknown string stays rejected (distinct from omitted None)
    with pytest.raises(JobServiceError):
        normalize_quality_preset("", output_format="MP3")
    with pytest.raises(JobServiceError):
        normalize_quality_preset("Ultra", output_format="MP4")

    # validate_job_request_params applies defaults cleanly when conversion requirement is bypassed
    _, _, _, fmt_mp3, qual_mp3, ext_mp3 = validate_job_request_params(
        raw_filename="clip.mp4",
        output_format="MP3",
        quality_preset=None,
        authorization_confirmed=True,
        require_implemented=False,
    )
    assert (fmt_mp3, qual_mp3, ext_mp3) == ("MP3", "Medium", ".mp3")

    _, _, _, fmt_wav, qual_wav, ext_wav = validate_job_request_params(
        raw_filename="song.flac",
        output_format="WAV",
        quality_preset=None,
        authorization_confirmed=True,
        require_implemented=False,
    )
    assert (fmt_wav, qual_wav, ext_wav) == ("WAV", "High", ".wav")

    # Explicit preset preserved for MP3 when supplied
    _, _, _, _, qual_mp3_explicit, _ = validate_job_request_params(
        raw_filename="clip.mp4",
        output_format="MP3",
        quality_preset="High",
        authorization_confirmed=True,
        require_implemented=False,
    )
    assert qual_mp3_explicit == "High"

    # HTTP POST /api/jobs defaults omitted MP4 preset to High
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as client:
        res = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("omitted_preset.mp4", VALID_MP4_HEADER, "video/mp4")},
            data={"output_format": "MP4", "authorization_confirmed": "true"},
        )
        assert res.status_code == 202
        assert res.json()["quality_preset"] == "High"

    # SQLite schema CHECK constraint remains High/Medium/Low without migrations
    with sqlite3.connect(settings.database_path) as conn:
        sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='media_jobs'"
        ).fetchone()
    assert sql_row is not None
    assert "quality_preset IN ('High', 'Medium', 'Low')" in sql_row[0]


# ---------------------------------------------------------------------------
# 4. Admission & Conversion Safety Tests
# ---------------------------------------------------------------------------


def test_wav_aac_webm_and_missing_tooling_mp3_rejected_before_admission(tmp_path: Path):
    settings = Settings(
        storage_dir=tmp_path / "storage",
        worker_max_pending_jobs=5,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        worker = app.state.job_worker
        for fmt, filename, payload in (
            ("WAV", "clip.mp4", VALID_MP4_HEADER),
            ("WAV", "song.wav", VALID_WAV_HEADER),
            ("AAC", "clip.mp4", VALID_MP4_HEADER),
            ("WebM", "clip.mp4", VALID_MP4_HEADER),
        ):
            res = client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": (filename, payload, "application/octet-stream")},
                data={"output_format": fmt, "authorization_confirmed": "true"},
            )
            assert res.status_code == 400
            assert worker.reserved_count() == 0

        with session_scope(app.state.db_session_factory) as session:
            total_rows = session.execute(text("SELECT COUNT(*) FROM media_jobs")).scalar_one()
        assert total_rows == 0
        assert list(settings.inputs_dir.rglob("*")) == []
        assert list(settings.work_dir.rglob("*")) == []
        assert list(settings.outputs_dir.rglob("*")) == []

        # normalize_output_format allows MP4 & MP3 and rejects WAV cleanly
        assert normalize_output_format("MP4") == ("MP4", "video", ".mp4")
        assert normalize_output_format("MP3") == ("MP3", "audio", ".mp3")
        with pytest.raises(JobServiceError):
            normalize_output_format("WAV")

    # Tooling unavailable must also reject MP3 before queue admission with no leaks
    missing_tools_settings = Settings(
        storage_dir=tmp_path / "storage_no_tools",
        ffmpeg_path="nonexistent-ffmpeg-binary-9999",
        worker_max_pending_jobs=5,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: missing_tools_settings
    with TestClient(app) as client:
        worker = app.state.job_worker
        res_no_tool = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("song.mp3", VALID_MP3_HEADER, "audio/mpeg")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        assert res_no_tool.status_code == 503
        assert worker.reserved_count() == 0
        with session_scope(app.state.db_session_factory) as session:
            total_rows = session.execute(text("SELECT COUNT(*) FROM media_jobs")).scalar_one()
        assert total_rows == 0
        assert list(missing_tools_settings.inputs_dir.rglob("*")) == []
