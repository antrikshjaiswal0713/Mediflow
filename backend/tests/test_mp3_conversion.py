from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, update

from app.core.config import Settings, get_settings, resolve_executable
from app.core.security import hash_client_token
from app.db.database import init_database, session_scope
from app.main import app
from app.models.job import JobStatus, MediaJob, utc_now
from app.services import conversion_service, job_service
from app.services.conversion_service import (
    ConversionCancelledError,
    ConversionStepError,
    ValidatedAudioInfo,
    _select_audio_stream,
    build_ffmpeg_mp3_command,
    estimate_mp3_output_bytes,
    execute_mp3_conversion_job,
    select_mp3_channels,
    select_mp3_sample_rate,
    validate_audio_job_media_with_ffprobe,
    verify_mp3_output_with_ffprobe,
)
from app.services.job_service import StorageCleanupError, resolve_safe_input_file
from app.workers import job_worker as job_worker_mod

TRUSTED_ORIGIN = "http://127.0.0.1:5173"


def _require_ffmpeg() -> str:
    ffmpeg_bin = resolve_executable("ffmpeg")
    ffprobe_bin = resolve_executable("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("FFmpeg and FFprobe binaries required for MP3 conversion integration tests.")
    return ffmpeg_bin


def _synth_audio_bytes(
    *,
    filename: str = "sample.wav",
    duration: float = 0.5,
    sample_rate: int = 44100,
    channels: int = 2,
    extra_args: list[str] | None = None,
) -> bytes:
    ffmpeg_bin = _require_ffmpeg()
    ch_layout = {1: "mono", 2: "stereo", 6: "5.1"}.get(channels, "stereo")
    out_path = Path(filename).name
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / out_path
        cmd = [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate={sample_rate}:duration={duration}",
            "-aframes:v",
            "0",
        ]
        # Build channel layout cleanly via aevalsrc/pan or -ac
        cmd = [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate={sample_rate}:duration={duration}",
            "-ac",
            str(channels),
        ]
        if extra_args:
            cmd.extend(extra_args)
        else:
            if out_path.endswith(".mp3"):
                cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k"])
            elif out_path.endswith(".wav"):
                cmd.extend(["-c:a", "pcm_s16le"])
            elif out_path.endswith(".flac"):
                cmd.extend(["-c:a", "flac"])
            elif out_path.endswith(".m4a"):
                cmd.extend(["-c:a", "aac"])
            elif out_path.endswith(".ogg"):
                cmd.extend(["-c:a", "libvorbis"])
            elif out_path.endswith(".aac"):
                cmd.extend(["-c:a", "aac", "-f", "adts"])
        if channels == 6 and not extra_args:
            cmd.extend(["-channel_layout", ch_layout])
        cmd.append(str(out))
        subprocess.run(cmd, check=True, capture_output=True)
        return out.read_bytes()


def _synth_video_bytes(
    *,
    filename: str = "sample.mp4",
    duration: float = 0.6,
    size: str = "160x120",
    with_audio: bool = True,
    sample_rate: int = 44100,
    channels: int = 2,
) -> bytes:
    ffmpeg_bin = _require_ffmpeg()
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / Path(filename).name
        cmd = [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration}:size={size}:rate=10",
        ]
        if with_audio:
            cmd.extend(
                [
                    "-f",
                    "lavfi",
                    "-i",
                    f"sine=frequency=440:sample_rate={sample_rate}:duration={duration}",
                ]
            )
        if filename.endswith(".webm"):
            cmd.extend(["-c:v", "libvpx"])
            if with_audio:
                cmd.extend(["-c:a", "libvorbis", "-ac", str(channels)])
        else:
            cmd.extend(["-c:v", "libx264", "-preset", "ultrafast"])
            if with_audio:
                cmd.extend(["-c:a", "aac", "-ac", str(channels)])
        cmd.extend(["-shortest", str(out)])
        subprocess.run(cmd, check=True, capture_output=True)
        return out.read_bytes()


def _probe_raw_json(file_bytes: bytes, suffix: str = ".mp3") -> dict:
    ffprobe_bin = resolve_executable("ffprobe")
    assert ffprobe_bin is not None
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / f"probe{suffix}"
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


def _wait_for_terminal(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/jobs/{job_id}")
        assert res.status_code == 200
        body = res.json()
        if body["status"] in {"completed", "failed", "cancelled", "expired"}:
            return body
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not reach terminal state within {timeout}s.")


# ---------------------------------------------------------------------------
# 1. Encoding Profiles (High/Medium/Low + Omitted Default)
# ---------------------------------------------------------------------------


def test_mp3_encoding_profiles_high_medium_low_and_omitted_default(tmp_path: Path):
    wav_bytes = _synth_audio_bytes(filename="tone.wav", duration=1.0, sample_rate=44100, channels=2)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        # Omitted preset for MP3 must default to Medium (192 kbps)
        r_omitted = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("omitted.wav", wav_bytes, "audio/wav")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        assert r_omitted.status_code == 202
        omitted_job = r_omitted.json()
        assert omitted_job["quality_preset"] == "Medium"
        assert omitted_job["output_filename"] == "omitted_converted.mp3"
        assert omitted_job["download_url"] is None

        done_omitted = _wait_for_terminal(client, omitted_job["id"])
        assert done_omitted["status"] == "completed"
        assert done_omitted["progress_percent"] == 100
        assert done_omitted["download_url"] == f"/api/jobs/{omitted_job['id']}/download"

        dl_omitted = client.get(done_omitted["download_url"])
        assert dl_omitted.status_code == 200
        assert dl_omitted.headers["content-type"].startswith("audio/mpeg")
        assert 'filename="omitted_converted.mp3"' in dl_omitted.headers["content-disposition"]
        assert dl_omitted.headers["x-content-type-options"] == "nosniff"
        assert dl_omitted.headers["cache-control"] == "no-store"

        probe_med = _probe_raw_json(dl_omitted.content, ".mp3")
        assert abs(int(probe_med["streams"][0]["bit_rate"]) - 192000) < 20000

        # Explicit presets High (320k), Medium (192k), Low (128k)
        for preset, expected_bps in (("High", 320000), ("Medium", 192000), ("Low", 128000)):
            r = client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": (f"{preset.lower()}.wav", wav_bytes, "audio/wav")},
                data={
                    "output_format": "MP3",
                    "quality_preset": preset,
                    "authorization_confirmed": "true",
                },
            )
            assert r.status_code == 202
            created = r.json()
            assert created["quality_preset"] == preset
            done = _wait_for_terminal(client, created["id"])
            assert done["status"] == "completed"
            dl = client.get(done["download_url"])
            assert dl.status_code == 200
            probe = _probe_raw_json(dl.content, ".mp3")
            assert probe["format"]["format_name"] == "mp3"
            assert probe["streams"][0]["codec_name"] == "mp3"
            assert abs(int(probe["streams"][0]["bit_rate"]) - expected_bps) < 25000


# ---------------------------------------------------------------------------
# 2. Sample-Rate and Channel Policy
# ---------------------------------------------------------------------------


def test_mp3_sample_rate_and_channel_policy_boundaries():
    for rate in (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000):
        assert select_mp3_sample_rate(rate) == rate

    assert select_mp3_sample_rate(40000) == 32000
    assert select_mp3_sample_rate(96000) == 48000
    assert select_mp3_sample_rate(384000) == 48000
    assert select_mp3_sample_rate(15999) == 12000

    with pytest.raises(ConversionStepError) as low_rate:
        select_mp3_sample_rate(7999)
    assert low_rate.value.error_code == "UNSUPPORTED_AUDIO_STREAM"

    assert select_mp3_channels(1) == 1
    assert select_mp3_channels(2) == 2
    assert select_mp3_channels(6) == 2
    assert select_mp3_channels(8) == 2
    assert select_mp3_channels(16) == 2

    with pytest.raises(ConversionStepError) as bad_ch:
        select_mp3_channels(0)
    assert bad_ch.value.error_code == "UNSUPPORTED_AUDIO_STREAM"


def test_mp3_real_encoding_preserves_mono_avoids_upsampling_and_downmixes_multichannel(
    tmp_path: Path,
):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    # 22.05 kHz mono input -> must preserve 22050 Hz and 1 ch (never upsample or upmix)
    mono_22k_wav = _synth_audio_bytes(filename="mono22k.wav", sample_rate=22050, channels=1)
    # 96 kHz stereo WAV -> must downsample to <= 48000 Hz
    stereo_96k_wav = _synth_audio_bytes(filename="hi96k.wav", sample_rate=96000, channels=2)
    # 48 kHz 5.1 (6 ch) WAV -> must downmix to 2 ch stereo
    surround_6ch_wav = _synth_audio_bytes(
        filename="surround.wav",
        sample_rate=48000,
        channels=6,
        extra_args=["-c:a", "pcm_s16le"],
    )

    with TestClient(app) as client:
        for fname, payload, exp_rate, exp_ch in (
            ("mono22k.wav", mono_22k_wav, 22050, 1),
            ("hi96k.wav", stereo_96k_wav, 48000, 2),
            ("surround.wav", surround_6ch_wav, 48000, 2),
        ):
            r = client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": (fname, payload, "audio/wav")},
                data={"output_format": "MP3", "authorization_confirmed": "true"},
            )
            assert r.status_code == 202
            done = _wait_for_terminal(client, r.json()["id"])
            assert done["status"] == "completed"
            dl = client.get(done["download_url"])
            assert dl.status_code == 200
            probe = _probe_raw_json(dl.content, ".mp3")
            assert len(probe["streams"]) == 1
            assert int(probe["streams"][0]["sample_rate"]) == exp_rate
            assert int(probe["streams"][0]["channels"]) == exp_ch


# ---------------------------------------------------------------------------
# 3. Input Types, Multi-Stream Selection, Artwork & 4K/8K Exemption
# ---------------------------------------------------------------------------


def test_mp3_converts_all_supported_audio_and_video_inputs_and_strips_artwork(tmp_path: Path):
    ffmpeg_bin = _require_ffmpeg()
    settings = Settings(
        storage_dir=tmp_path / "storage",
        max_video_width=1920,
        max_video_height=1080,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    # All audio formats + all video formats + 4K video
    inputs: list[tuple[str, bytes]] = [
        ("in.mp3", _synth_audio_bytes(filename="in.mp3", duration=0.4)),
        ("in.wav", _synth_audio_bytes(filename="in.wav", duration=0.4)),
        ("in.flac", _synth_audio_bytes(filename="in.flac", duration=0.4)),
        ("in.m4a", _synth_audio_bytes(filename="in.m4a", duration=0.4)),
        ("in.ogg", _synth_audio_bytes(filename="in.ogg", duration=0.4)),
        ("in.aac", _synth_audio_bytes(filename="in.aac", duration=0.4)),
        ("in.mp4", _synth_video_bytes(filename="in.mp4", duration=0.4)),
        ("in.mov", _synth_video_bytes(filename="in.mov", duration=0.4)),
        ("in.webm", _synth_video_bytes(filename="in.webm", duration=0.4)),
        ("in.mkv", _synth_video_bytes(filename="in.mkv", duration=0.4)),
        ("uhd4k.mp4", _synth_video_bytes(filename="uhd4k.mp4", duration=0.1, size="3840x2160")),
    ]

    # MP3 with attached cover art (output MP3 must have zero attached_pic/video streams)
    art_mp3 = tmp_path / "with_art.mp3"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.4",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=32x32:d=0.4",
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "libmp3lame",
            "-c:v",
            "mjpeg",
            "-id3v2_version",
            "3",
            "-disposition:v:0",
            "attached_pic",
            str(art_mp3),
        ],
        check=True,
        capture_output=True,
    )
    inputs.append(("with_art.mp3", art_mp3.read_bytes()))

    with TestClient(app) as client:
        for fname, payload in inputs:
            r = client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": (fname, payload, "application/octet-stream")},
                data={"output_format": "MP3", "authorization_confirmed": "true"},
            )
            assert r.status_code == 202, f"Failed admission for {fname}: {r.text}"
            done = _wait_for_terminal(client, r.json()["id"], timeout=20.0)
            assert done["status"] == "completed", f"{fname} failed: {done}"
            dl = client.get(done["download_url"])
            assert dl.status_code == 200
            probe = _probe_raw_json(dl.content, ".mp3")
            assert len(probe["streams"]) == 1
            assert probe["streams"][0]["codec_type"] == "audio"
            assert probe["streams"][0]["codec_name"] == "mp3"

        # Silent video must fail with NO_AUDIO_STREAM
        silent_mp4 = _synth_video_bytes(filename="silent.mp4", with_audio=False, duration=0.4)
        r_silent = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("silent.mp4", silent_mp4, "video/mp4")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        assert r_silent.status_code == 202
        done_silent = _wait_for_terminal(client, r_silent.json()["id"])
        assert done_silent["status"] == "failed"
        assert done_silent["error_code"] == "NO_AUDIO_STREAM"
        assert done_silent["download_url"] is None


def test_mp3_selects_default_audio_stream_from_multistream_video_and_guards_malformed_disposition(
    tmp_path: Path,
):
    ffmpeg_bin = _require_ffmpeg()
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    multi_mkv = tmp_path / "multi_audio.mkv"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=0.4:size=160x120:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=0.4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=48000:duration=0.4",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-map",
            "2:a",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a:0",
            "aac",
            "-ac:a:0",
            "1",
            "-c:a:1",
            "libvorbis",
            "-ac:a:1",
            "2",
            "-disposition:a:0",
            "0",
            "-disposition:a:1",
            "default",
            str(multi_mkv),
        ],
        check=True,
        capture_output=True,
    )

    with TestClient(app) as client:
        r = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("multi.mkv", multi_mkv.read_bytes(), "video/x-matroska")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        assert r.status_code == 202
        done = _wait_for_terminal(client, r.json()["id"])
        assert done["status"] == "completed"
        dl = client.get(done["download_url"])
        probe = _probe_raw_json(dl.content, ".mp3")
        # Default stream 1 was 48000 Hz stereo (stream 0 was 44100 Hz mono)
        assert int(probe["streams"][0]["sample_rate"]) == 48000
        assert int(probe["streams"][0]["channels"]) == 2

    # Defensive check on malformed non-dict `disposition` inside _select_audio_stream()
    rel_idx, _s, codec, sr, ch, _br, cnt = _select_audio_stream(
        [
            {
                "codec_type": "audio",
                "codec_name": "aac",
                "sample_rate": "44100",
                "channels": 2,
                "disposition": "malformed-string",
            }
        ]
    )
    assert (rel_idx, codec, sr, ch, cnt) == (0, "aac", 44100, 2, 1)


def test_mp3_8k_video_with_audio_passes_resolved_audio_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(storage_dir=tmp_path / "storage", max_video_width=1920, max_video_height=1080)
    settings.inputs_dir.mkdir(parents=True, exist_ok=True)
    job_dir = settings.inputs_dir / "8kjob"
    job_dir.mkdir()
    staged = job_dir / "in.mp4"
    staged.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128)
    safe_staged = resolve_safe_input_file(settings, "inputs/8kjob/in.mp4")
    assert safe_staged is not None

    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {
            "format": {"format_name": "mp4", "duration": "30.0"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 7680, "height": 4320},
                {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2},
            ],
        },
    )
    validated = validate_audio_job_media_with_ffprobe(
        safe_staged, input_extension=".mp4", settings=settings
    )
    assert validated.media_kind == "video"
    assert validated.audio_stream_index == 0
    assert validated.duration_seconds == 30.0


# ---------------------------------------------------------------------------
# 4. Duration, Predicted Size, Live 1x Cap, and Timeout Tests
# ---------------------------------------------------------------------------


def test_mp3_missing_and_inconsistent_input_duration_require_verified_post_conversion_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wav_bytes = _synth_audio_bytes(filename="real.wav", duration=0.5, sample_rate=44100, channels=2)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    # Simulate pre-conversion FFprobe returning missing duration while conversion produces real 0.5s MP3
    orig_validate = conversion_service.validate_audio_job_media_with_ffprobe

    def missing_duration_validate(staged_file, **kwargs):
        real_info = orig_validate(staged_file, **kwargs)
        return ValidatedAudioInfo(
            format_name=real_info.format_name,
            media_kind=real_info.media_kind,
            audio_stream_index=real_info.audio_stream_index,
            audio_codec=real_info.audio_codec,
            sample_rate=real_info.sample_rate,
            channels=real_info.channels,
            duration_seconds=None,
            duration_reliable=False,
            duration_source="missing",
            bit_rate=real_info.bit_rate,
            audio_stream_count=real_info.audio_stream_count,
            has_video_stream=real_info.has_video_stream,
        )

    monkeypatch.setattr(job_worker_mod, "validate_audio_job_media_with_ffprobe", missing_duration_validate)

    with TestClient(app) as client:
        r = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("nodur.wav", wav_bytes, "audio/wav")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        assert r.status_code == 202
        done = _wait_for_terminal(client, r.json()["id"])
        assert done["status"] == "completed"
        assert done["progress_percent"] == 100
        # Populated cleanly from mandatory post-conversion FFprobe verification
        assert done["duration_seconds"] is not None and done["duration_seconds"] > 0

        # Inconsistent container/stream duration also passes only when verified post-conversion output <= 600s
        def inconsistent_validate(staged_file, **kwargs):
            real_info = orig_validate(staged_file, **kwargs)
            return ValidatedAudioInfo(
                format_name=real_info.format_name,
                media_kind=real_info.media_kind,
                audio_stream_index=real_info.audio_stream_index,
                audio_codec=real_info.audio_codec,
                sample_rate=real_info.sample_rate,
                channels=real_info.channels,
                duration_seconds=120.0,
                duration_reliable=False,
                duration_source="container_and_stream",
                bit_rate=real_info.bit_rate,
                audio_stream_count=real_info.audio_stream_count,
                has_video_stream=real_info.has_video_stream,
            )

        monkeypatch.setattr(
            job_worker_mod, "validate_audio_job_media_with_ffprobe", inconsistent_validate
        )
        r2 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("mismatch.wav", wav_bytes, "audio/wav")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        assert r2.status_code == 202
        done2 = _wait_for_terminal(client, r2.json()["id"])
        assert done2["status"] == "completed"
        assert done2["duration_seconds"] is not None and done2["duration_seconds"] < 5.0


def test_mp3_boundary_600s_accepted_and_over_600s_rejected_pre_and_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wav_bytes = _synth_audio_bytes(filename="short.wav", duration=0.4)
    out_file = tmp_path / "valid.mp3"
    out_file.write_bytes(_synth_audio_bytes(filename="o.mp3", duration=0.4))
    settings = Settings(storage_dir=tmp_path / "storage", max_media_duration_seconds=600.0)

    # Exactly 600.0s passes verify_mp3_output_with_ffprobe; 600.1s raises DURATION_EXCEEDED
    for test_dur, should_pass in ((600.0, True), (600.1, False)):
        monkeypatch.setattr(
            conversion_service,
            "_run_monitored_ffprobe",
            lambda *_a, d=test_dur, **_kw: {
                "format": {"format_name": "mp3", "duration": str(d)},
                "streams": [
                    {
                        "codec_type": "audio",
                        "codec_name": "mp3",
                        "sample_rate": "44100",
                        "channels": 2,
                        "duration": str(d),
                    }
                ],
            },
        )
        if should_pass:
            sz, verified_d = verify_mp3_output_with_ffprobe(out_file, settings=settings)
            assert sz > 0 and verified_d == 600.0
        else:
            with pytest.raises(ConversionStepError) as exc:
                verify_mp3_output_with_ffprobe(out_file, settings=settings)
            assert exc.value.error_code == "DURATION_EXCEEDED"

    # End-to-end: if post-conversion MP3 output reports >600s or missing duration, output is never promoted
    monkeypatch.undo()
    settings2 = Settings(storage_dir=tmp_path / "storage2", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings2
    orig_verify = conversion_service.verify_mp3_output_with_ffprobe

    for bad_code in ("DURATION_EXCEEDED", "OUTPUT_VALIDATION_FAILED"):
        monkeypatch.setattr(
            conversion_service,
            "verify_mp3_output_with_ffprobe",
            lambda *_a, code=bad_code, **_kw: (_ for _ in ()).throw(
                ConversionStepError(code, "Simulated post-conversion rejection.")
            ),
        )
        with TestClient(app) as client:
            res = client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": ("clip.wav", wav_bytes, "audio/wav")},
                data={"output_format": "MP3", "authorization_confirmed": "true"},
            )
            done = _wait_for_terminal(client, res.json()["id"])
            assert done["status"] == "failed"
            assert done["error_code"] == bad_code
            assert done["download_url"] is None
            assert list(settings2.outputs_dir.rglob("*.mp3")) == []

    monkeypatch.setattr(conversion_service, "verify_mp3_output_with_ffprobe", orig_verify)


def test_mp3_predicted_size_and_strict_1x_live_output_size_cap_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assert estimate_mp3_output_bytes(60.0, 320) == 2_400_000
    assert estimate_mp3_output_bytes(10.0, 192) == 240_000

    wav_file = tmp_path / "src.wav"
    wav_file.write_bytes(_synth_audio_bytes(filename="src.wav", duration=0.4))
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)

    # 1. Predicted size check rejects BEFORE invoking _popen_isolated
    popen_calls = 0

    def spy_popen(cmd):
        nonlocal popen_calls
        popen_calls += 1
        return conversion_service._popen_isolated(cmd)

    monkeypatch.setattr(conversion_service, "_popen_isolated", spy_popen)
    monkeypatch.setattr(Settings, "max_output_size_bytes", property(lambda self: 100_000))
    info_long = ValidatedAudioInfo(
        format_name="wav",
        media_kind="audio",
        audio_stream_index=0,
        audio_codec="pcm_s16le",
        sample_rate=44100,
        channels=2,
        duration_seconds=30.0,
        duration_reliable=True,
        duration_source="container_and_stream",
        bit_rate=1411200,
        audio_stream_count=1,
        has_video_stream=False,
    )
    with pytest.raises(ConversionStepError) as pred_exc:
        execute_mp3_conversion_job(
            job_id="11111111-1111-4111-8111-111111111111",
            input_file=wav_file,
            validated=info_long,
            quality_preset="High",
            settings=settings,
            stop_event=threading.Event(),
            should_cancel=lambda: False,
            on_progress=lambda _p: None,
        )
    assert pred_exc.value.error_code == "OUTPUT_TOO_LARGE"
    assert popen_calls == 0

    # 2. Live 1x size monitor kills process immediately when total work bytes exceed 1x cap (NOT 2x)
    monkeypatch.undo()
    live_cap_settings = Settings(storage_dir=tmp_path / "s_live", rate_limit_enabled=False)
    monkeypatch.setattr(Settings, "max_output_size_bytes", property(lambda self: 1024))
    terminated_pids: list[int] = []
    orig_term = conversion_service._terminate_and_reap_sync

    def spy_term(proc):
        terminated_pids.append(proc.pid)
        return orig_term(proc)

    monkeypatch.setattr(conversion_service, "_terminate_and_reap_sync", spy_term)
    monkeypatch.setattr(
        conversion_service,
        "build_ffmpeg_mp3_command",
        lambda _ff, _inp, tmp_out, **_kw: [
            sys.executable,
            "-c",
            f"open({str(tmp_out)!r}, 'wb').write(b'A' * 1500); import time; time.sleep(10)",
        ],
    )
    info_nodur = ValidatedAudioInfo(
        format_name="wav",
        media_kind="audio",
        audio_stream_index=0,
        audio_codec="pcm_s16le",
        sample_rate=44100,
        channels=2,
        duration_seconds=None,
        duration_reliable=False,
        duration_source="missing",
        bit_rate=None,
        audio_stream_count=1,
        has_video_stream=False,
    )
    with pytest.raises(ConversionStepError) as live_exc:
        execute_mp3_conversion_job(
            job_id="22222222-2222-4222-8222-222222222222",
            input_file=wav_file,
            validated=info_nodur,
            quality_preset="Medium",
            settings=live_cap_settings,
            stop_event=threading.Event(),
            should_cancel=lambda: False,
            on_progress=lambda _p: None,
        )
    assert live_exc.value.error_code == "OUTPUT_TOO_LARGE"
    assert len(terminated_pids) == 1
    assert not (live_cap_settings.work_dir / "mfjob_22222222-2222-4222-8222-222222222222").exists()
    assert list(live_cap_settings.outputs_dir.rglob("*")) == []

    # 3. Unconditional wall-clock timeout even when input duration is missing
    monkeypatch.undo()
    timeout_settings = Settings(storage_dir=tmp_path / "s_to")
    monkeypatch.setattr(timeout_settings, "conversion_timeout_seconds", 0.1)
    monkeypatch.setattr(conversion_service, "_terminate_and_reap_sync", spy_term)
    monkeypatch.setattr(
        conversion_service,
        "build_ffmpeg_mp3_command",
        lambda *_a, **_kw: [sys.executable, "-c", "import time; time.sleep(10)"],
    )
    with pytest.raises(ConversionStepError) as to_exc:
        execute_mp3_conversion_job(
            job_id="33333333-3333-4333-8333-333333333333",
            input_file=wav_file,
            validated=info_nodur,
            quality_preset="Medium",
            settings=timeout_settings,
            stop_event=threading.Event(),
            should_cancel=lambda: False,
            on_progress=lambda _p: None,
        )
    assert to_exc.value.error_code == "CONVERSION_TIMEOUT"
    assert len(terminated_pids) == 2


# ---------------------------------------------------------------------------
# 5. Output Verification Rejection Matrix
# ---------------------------------------------------------------------------


def test_verify_mp3_output_rejects_all_invalid_and_unsafe_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(storage_dir=tmp_path / "storage", max_media_duration_seconds=600.0)
    real_mp3 = tmp_path / "real.mp3"
    real_mp3.write_bytes(_synth_audio_bytes(filename="real.mp3", duration=0.4))

    # Valid passes cleanly
    sz, dur = verify_mp3_output_with_ffprobe(real_mp3, settings=settings)
    assert sz > 0 and dur > 0

    # Empty output
    empty_mp3 = tmp_path / "empty.mp3"
    empty_mp3.write_bytes(b"")
    with pytest.raises(ConversionStepError) as exc_empty:
        verify_mp3_output_with_ffprobe(empty_mp3, settings=settings)
    assert exc_empty.value.error_code == "OUTPUT_VALIDATION_FAILED"

    # Output larger than configured limit
    monkeypatch.setattr(Settings, "max_output_size_bytes", property(lambda self: 100))
    with pytest.raises(ConversionStepError) as exc_big:
        verify_mp3_output_with_ffprobe(real_mp3, settings=settings)
    assert exc_big.value.error_code == "OUTPUT_TOO_LARGE"
    monkeypatch.undo()

    # Wrong signature / container bytes
    bad_sig = tmp_path / "notmp3.mp3"
    bad_sig.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64)
    with pytest.raises(ConversionStepError) as exc_sig:
        verify_mp3_output_with_ffprobe(bad_sig, settings=settings)
    assert exc_sig.value.error_code == "OUTPUT_VALIDATION_FAILED"

    # FFprobe payload defects
    base_audio = {
        "codec_type": "audio",
        "codec_name": "mp3",
        "sample_rate": "44100",
        "channels": 2,
        "duration": "1.0",
    }
    bad_payloads = [
        # Wrong container
        ({"format_name": "wav", "duration": "1.0"}, [base_audio]),
        # Wrong codec
        ({"format_name": "mp3", "duration": "1.0"}, [{**base_audio, "codec_name": "aac"}]),
        # Unexpected video stream
        (
            {"format_name": "mp3", "duration": "1.0"},
            [base_audio, {"codec_type": "video", "codec_name": "h264"}],
        ),
        # Attached picture stream on audio or as extra stream
        (
            {"format_name": "mp3", "duration": "1.0"},
            [base_audio, {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}}],
        ),
        ({"format_name": "mp3", "duration": "1.0"}, [{**base_audio, "disposition": {"attached_pic": 1}}]),
        # Subtitle/data stream
        ({"format_name": "mp3", "duration": "1.0"}, [base_audio, {"codec_type": "subtitle"}]),
        # Invalid sample rate
        ({"format_name": "mp3", "duration": "1.0"}, [{**base_audio, "sample_rate": "96000"}]),
        ({"format_name": "mp3", "duration": "1.0"}, [{**base_audio, "sample_rate": "4000"}]),
        # Invalid channel count
        ({"format_name": "mp3", "duration": "1.0"}, [{**base_audio, "channels": 6}]),
        ({"format_name": "mp3", "duration": "1.0"}, [{**base_audio, "channels": 0}]),
        # Missing / invalid / inconsistent duration
        ({"format_name": "mp3"}, [{**base_audio, "duration": None}]),
        ({"format_name": "mp3", "duration": "0"}, [base_audio]),
        ({"format_name": "mp3", "duration": "1.0"}, [{**base_audio, "duration": "50.0"}]),
    ]
    for fmt_obj, streams_obj in bad_payloads:
        monkeypatch.setattr(
            conversion_service,
            "_run_monitored_ffprobe",
            lambda *_a, f=fmt_obj, s=streams_obj, **_kw: {"format": f, "streams": s},
        )
        with pytest.raises(ConversionStepError) as exc_p:
            verify_mp3_output_with_ffprobe(real_mp3, settings=settings)
        assert exc_p.value.error_code == "OUTPUT_VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# 6. Command Construction, Security, Cancellation & Cleanup Ordering
# ---------------------------------------------------------------------------


def test_mp3_command_security_flags_and_symlink_containment(tmp_path: Path):
    cmd = build_ffmpeg_mp3_command(
        "ffmpeg",
        tmp_path / "in.mp4",
        tmp_path / "out.mp3",
        audio_stream_index=1,
        quality_preset="High",
        target_sample_rate=44100,
        target_channels=2,
        ffmpeg_threads=2,
    )
    assert cmd[0] == "ffmpeg"
    proto_idx = cmd.index("-protocol_whitelist")
    input_idx = cmd.index("-i")
    assert cmd[proto_idx + 1] == "file"
    assert proto_idx < input_idx
    assert "-vn" in cmd and "-sn" in cmd and "-dn" in cmd
    assert cmd[cmd.index("-map") + 1] == "0:a:1"
    assert cmd[cmd.index("-map_metadata") + 1] == "-1"
    assert cmd[cmd.index("-map_chapters") + 1] == "-1"
    assert cmd[cmd.index("-id3v2_version") + 1] == "0"
    assert cmd[cmd.index("-c:a") + 1] == "libmp3lame"
    assert cmd[cmd.index("-b:a") + 1] == "320k"
    assert cmd[cmd.index("-progress") + 1] == "pipe:1"
    assert all("http://" not in arg and "https://" not in arg for arg in cmd)

    # Path traversal containment
    settings = Settings(storage_dir=tmp_path / "storage")
    assert resolve_safe_input_file(settings, "../../etc/passwd") is None

    # Symlink rejection
    real_target = tmp_path / "secret.wav"
    real_target.write_bytes(b"RIFF\x24\x00\x00\x00WAVE")
    sym_link = tmp_path / "sym.wav"
    try:
        sym_link.symlink_to(real_target)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this Windows host.")
    with pytest.raises(ConversionStepError) as sym_exc:
        execute_mp3_conversion_job(
            job_id="44444444-4444-4444-8444-444444444444",
            input_file=sym_link,
            validated=ValidatedAudioInfo(
                format_name="wav",
                media_kind="audio",
                audio_stream_index=0,
                audio_codec="pcm_s16le",
                sample_rate=44100,
                channels=2,
                duration_seconds=1.0,
                duration_reliable=True,
                duration_source="container",
                bit_rate=None,
                audio_stream_count=1,
                has_video_stream=False,
            ),
            quality_preset="Medium",
            settings=settings,
            stop_event=threading.Event(),
            should_cancel=lambda: False,
            on_progress=lambda _p: None,
        )
    assert sym_exc.value.error_code == "INPUT_FILE_UNAVAILABLE"


def test_mp3_cancellation_cleanup_failure_and_startup_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wav_bytes = _synth_audio_bytes(filename="cancel.wav", duration=0.4)
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    # 1. Cancel during MP3 conversion -> process reaped, cancelled terminal state, dirs cleaned
    proc_started = threading.Event()
    orig_popen = conversion_service._popen_isolated
    orig_term = conversion_service._terminate_and_reap_sync
    killed: list[int] = []

    def spy_popen(cmd):
        p = orig_popen(cmd)
        if any("sleep(15)" in str(part) for part in cmd):
            proc_started.set()
        return p

    def spy_term(proc):
        killed.append(proc.pid)
        return orig_term(proc)

    monkeypatch.setattr(conversion_service, "_popen_isolated", spy_popen)
    monkeypatch.setattr(conversion_service, "_terminate_and_reap_sync", spy_term)
    monkeypatch.setattr(
        conversion_service,
        "build_ffmpeg_mp3_command",
        lambda *_a, **_kw: [sys.executable, "-c", "import time; time.sleep(15)"],
    )

    with TestClient(app) as client:
        r = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("cancel.wav", wav_bytes, "audio/wav")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        assert r.status_code == 202
        jid = r.json()["id"]
        assert proc_started.wait(timeout=5.0)
        rc = client.post(f"/api/jobs/{jid}/cancel", headers={"Origin": TRUSTED_ORIGIN})
        assert rc.status_code == 200
        done = _wait_for_terminal(client, jid)
        assert done["status"] == "cancelled"
        assert done["error_code"] == "CANCELLED_BY_USER"
        assert done["download_url"] is None
        assert len(killed) >= 1
        assert not (settings.inputs_dir / jid).exists()
        assert not (settings.work_dir / f"mfjob_{jid}").exists()
        assert not (settings.outputs_dir / jid).exists()

    # 2. Cleanup failure after promotion never marks completed or leaves output
    monkeypatch.undo()
    settings2 = Settings(storage_dir=tmp_path / "storage2", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings2
    monkeypatch.setattr(
        job_worker_mod,
        "strict_cleanup_job_directories",
        lambda *_a, **_kw: (_ for _ in ()).throw(StorageCleanupError("Injected fail")),
    )
    with TestClient(app) as client:
        r2 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("cleanfail.wav", wav_bytes, "audio/wav")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        done2 = _wait_for_terminal(client, r2.json()["id"])
        assert done2["status"] == "failed"
        assert done2["error_code"] == "STORAGE_CLEANUP_FAILED"
        assert done2["download_url"] is None
        assert not (settings2.outputs_dir / r2.json()["id"]).exists()

    # 3. Cancel winning right before final completed DB transaction cleans promoted MP3
    monkeypatch.undo()
    settings3 = Settings(storage_dir=tmp_path / "storage3", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings3
    orig_strict = job_worker_mod.strict_cleanup_job_directories

    def cancel_after_cleanup(s, jid, **kw):
        res = orig_strict(s, jid, **kw)
        with session_scope(app.state.db_session_factory) as db_sess:
            db_sess.execute(
                update(MediaJob).where(MediaJob.id == jid).values(cancel_requested=True)
            )
        return res

    monkeypatch.setattr(job_worker_mod, "strict_cleanup_job_directories", cancel_after_cleanup)
    with TestClient(app) as client:
        r3 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("race.wav", wav_bytes, "audio/wav")},
            data={"output_format": "MP3", "authorization_confirmed": "true"},
        )
        done3 = _wait_for_terminal(client, r3.json()["id"])
        assert done3["status"] == "cancelled"
        assert done3["error_code"] == "CANCELLED_BY_USER"
        assert done3["download_url"] is None
        assert not (settings3.outputs_dir / r3.json()["id"]).exists()

    # 4. Startup recovery cleans interrupted MP3 job while keeping completed MP3 job
    monkeypatch.undo()
    settings4 = Settings(storage_dir=tmp_path / "storage4", rate_limit_enabled=False)
    eng, fac = init_database(settings4)
    int_id = "99999999-1111-4111-8111-000000000001"
    done_id = "99999999-1111-4111-8111-000000000002"
    (settings4.outputs_dir / int_id).mkdir(parents=True, exist_ok=True)
    (settings4.outputs_dir / int_id / "x.mp3").write_bytes(b"orphaned")
    (settings4.work_dir / f"mfjob_{int_id}").mkdir(parents=True, exist_ok=True)
    (settings4.outputs_dir / done_id).mkdir(parents=True, exist_ok=True)
    done_file = settings4.outputs_dir / done_id / "keep.mp3"
    done_file.write_bytes(b"ID3ok")
    now = utc_now()
    try:
        with session_scope(fac) as sess:
            for jid, st, out_p in ((int_id, "processing", None), (done_id, "completed", f"outputs/{done_id}/keep.mp3")):
                sess.add(
                    MediaJob(
                        id=jid,
                        status=st,
                        media_kind="audio",
                        input_filename="x.wav",
                        input_path=None if out_p else f"inputs/{jid}/x.wav",
                        output_filename="x_converted.mp3",
                        output_path=out_p,
                        input_size_bytes=100,
                        output_size_bytes=5 if out_p else None,
                        input_format="wav",
                        output_format="MP3",
                        duration_seconds=1.0,
                        progress_percent=100 if out_p else 50,
                        owner_token_hash="k" * 64,
                        quality_preset="Medium",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                        started_at=now,
                        completed_at=now if out_p else None,
                        expires_at=now + timedelta(minutes=60),
                    )
                )
    finally:
        eng.dispose()

    app.dependency_overrides[get_settings] = lambda: settings4
    with TestClient(app):
        with session_scope(app.state.db_session_factory) as sess:
            row_int = sess.get(MediaJob, int_id)
            row_done = sess.get(MediaJob, done_id)
            assert row_int is not None and row_int.status == "failed"
            assert row_int.error_code == "WORKER_INTERRUPTED"
            assert row_done is not None and row_done.status == "completed"
    assert not (settings4.outputs_dir / int_id).exists()
    assert not (settings4.work_dir / f"mfjob_{int_id}").exists()
    assert done_file.exists()
