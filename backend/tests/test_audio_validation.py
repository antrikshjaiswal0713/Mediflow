from pathlib import Path
import subprocess
import tempfile

import pytest

from app.core.config import Settings, resolve_executable
from app.services import conversion_service
from app.services.conversion_service import (
    ConversionStepError,
    ValidatedAudioInfo,
    validate_audio_job_media_with_ffprobe,
)


def _require_ffmpeg() -> str:
    ffmpeg_bin = resolve_executable("ffmpeg")
    ffprobe_bin = resolve_executable("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("FFmpeg and FFprobe binaries required for audio validation integration tests.")
    return ffmpeg_bin


def _synth_audio_file(tmp_path: Path, filename: str, extra_args: list[str] | None = None) -> Path:
    ffmpeg_bin = _require_ffmpeg()
    out = tmp_path / filename
    cmd = [
        ffmpeg_bin,
        "-y",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=0.4",
    ]
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(str(out))
    subprocess.run(cmd, check=True, capture_output=True)
    return out


def _synth_video_file(
    tmp_path: Path,
    filename: str,
    *,
    with_audio: bool = True,
    size: str = "160x120",
    duration: float = 0.4,
) -> Path:
    ffmpeg_bin = _require_ffmpeg()
    out = tmp_path / filename
    cmd = [
        ffmpeg_bin,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size={size}:rate=10",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"])
    cmd.extend(["-c:v", "libx264", "-preset", "ultrafast"])
    if with_audio:
        cmd.extend(["-c:a", "aac"])
    cmd.extend(["-shortest", str(out)])
    subprocess.run(cmd, check=True, capture_output=True)
    return out


def test_validate_audio_accepts_valid_mp3_wav_flac_and_video_with_audio(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage")

    mp3_file = _synth_audio_file(tmp_path, "sample.mp3", ["-c:a", "libmp3lame", "-b:a", "128k"])
    mp3_info = validate_audio_job_media_with_ffprobe(
        mp3_file, input_extension=".mp3", settings=settings
    )
    assert isinstance(mp3_info, ValidatedAudioInfo)
    assert mp3_info.media_kind == "audio"
    assert mp3_info.audio_codec == "mp3"
    assert mp3_info.audio_stream_index == 0
    assert mp3_info.sample_rate == 44100
    assert mp3_info.channels == 1
    assert mp3_info.duration_reliable is True
    assert mp3_info.duration_seconds and mp3_info.duration_seconds > 0

    wav_file = _synth_audio_file(tmp_path, "sample.wav", ["-c:a", "pcm_s16le", "-ac", "2", "-ar", "48000"])
    wav_info = validate_audio_job_media_with_ffprobe(
        wav_file, input_extension=".wav", settings=settings
    )
    assert wav_info.media_kind == "audio"
    assert wav_info.audio_codec == "pcm_s16le"
    assert wav_info.sample_rate == 48000
    assert wav_info.channels == 2
    assert wav_info.duration_reliable is True

    flac_file = _synth_audio_file(tmp_path, "sample.flac", ["-c:a", "flac"])
    flac_info = validate_audio_job_media_with_ffprobe(
        flac_file, input_extension=".flac", settings=settings
    )
    assert flac_info.audio_codec == "flac"
    assert flac_info.media_kind == "audio"

    m4a_file = _synth_audio_file(tmp_path, "sample.m4a", ["-c:a", "aac"])
    m4a_info = validate_audio_job_media_with_ffprobe(
        m4a_file, input_extension=".m4a", settings=settings
    )
    assert m4a_info.audio_codec == "aac"
    assert m4a_info.media_kind == "audio"

    ogg_file = _synth_audio_file(tmp_path, "sample.ogg", ["-c:a", "libvorbis"])
    ogg_info = validate_audio_job_media_with_ffprobe(
        ogg_file, input_extension=".ogg", settings=settings
    )
    assert ogg_info.audio_codec == "vorbis"
    assert ogg_info.media_kind == "audio"

    aac_file = _synth_audio_file(tmp_path, "sample.aac", ["-c:a", "aac", "-f", "adts"])
    aac_info = validate_audio_job_media_with_ffprobe(
        aac_file, input_extension=".aac", settings=settings
    )
    assert aac_info.audio_codec == "aac"
    assert aac_info.media_kind == "audio"

    video_file = _synth_video_file(tmp_path, "clip.mp4", with_audio=True)
    video_info = validate_audio_job_media_with_ffprobe(
        video_file, input_extension=".mp4", settings=settings
    )
    assert video_info.media_kind == "video"
    assert video_info.has_video_stream is True
    assert video_info.audio_codec == "aac"
    assert video_info.audio_stream_index == 0


def test_validate_audio_rejects_silent_video_with_no_audio_stream(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage")
    silent_mp4 = _synth_video_file(tmp_path, "silent.mp4", with_audio=False)

    with pytest.raises(ConversionStepError) as exc:
        validate_audio_job_media_with_ffprobe(
            silent_mp4, input_extension=".mp4", settings=settings
        )
    assert exc.value.error_code == "NO_AUDIO_STREAM"


def test_validate_audio_excludes_attached_picture_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ffmpeg_bin = _require_ffmpeg()
    settings = Settings(storage_dir=tmp_path / "storage")

    # 1. Real MP3 containing both audio and attached cover art must validate as pure audio
    mp3_with_art = tmp_path / "cover.mp3"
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
            "color=c=blue:s=32x32:d=0.4",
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
            str(mp3_with_art),
        ],
        check=True,
        capture_output=True,
    )
    info = validate_audio_job_media_with_ffprobe(
        mp3_with_art, input_extension=".mp3", settings=settings
    )
    assert info.media_kind == "audio"
    assert info.has_video_stream is False
    assert info.audio_codec == "mp3"

    # 2. Container holding only an attached-picture stream (no usable audio stream) fails NO_AUDIO_STREAM
    fake_mp3 = tmp_path / "art_only.mp3"
    fake_mp3.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x10" + b"\x00" * 128)
    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {
            "format": {"format_name": "mp3", "duration": "1.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "mjpeg",
                    "disposition": {"attached_pic": 1},
                }
            ],
        },
    )
    with pytest.raises(ConversionStepError) as exc:
        validate_audio_job_media_with_ffprobe(
            fake_mp3, input_extension=".mp3", settings=settings
        )
    assert exc.value.error_code == "NO_AUDIO_STREAM"


def test_validate_audio_multiple_streams_default_and_fallback(tmp_path: Path):
    ffmpeg_bin = _require_ffmpeg()
    settings = Settings(storage_dir=tmp_path / "storage")

    # Track 0: 44.1kHz mono (not default); Track 1: 48kHz stereo (disposition=default)
    mkv_default_second = tmp_path / "multi_default.mkv"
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
            str(mkv_default_second),
        ],
        check=True,
        capture_output=True,
    )
    info_def = validate_audio_job_media_with_ffprobe(
        mkv_default_second, input_extension=".mkv", settings=settings
    )
    assert info_def.audio_stream_index == 1
    assert info_def.audio_stream_count == 2
    assert info_def.audio_codec == "vorbis"
    assert info_def.sample_rate == 48000
    assert info_def.channels == 2

    # When neither stream is marked default, select the first usable audio stream (0)
    mkv_no_default = tmp_path / "multi_no_default.mkv"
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
            "0",
            str(mkv_no_default),
        ],
        check=True,
        capture_output=True,
    )
    info_first = validate_audio_job_media_with_ffprobe(
        mkv_no_default, input_extension=".mkv", settings=settings
    )
    assert info_first.audio_stream_index == 0
    assert info_first.audio_codec == "aac"
    assert info_first.sample_rate == 44100


def test_validate_audio_picks_first_usable_stream_when_stream_zero_unusable_and_no_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(storage_dir=tmp_path / "storage")
    header_mkv = tmp_path / "multi_unusable0.mkv"
    header_mkv.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 128)

    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {
            "format": {"format_name": "matroska,webm", "duration": "8.0"},
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": "unknown",
                    "sample_rate": "0",
                    "channels": 0,
                },
                {
                    "codec_type": "audio",
                    "codec_name": "opus",
                    "sample_rate": "48000",
                    "channels": 2,
                },
            ],
        },
    )
    info = validate_audio_job_media_with_ffprobe(
        header_mkv, input_extension=".mkv", settings=settings
    )
    assert info.audio_stream_index == 1
    assert info.audio_codec == "opus"
    assert info.sample_rate == 48000
    assert info.channels == 2


def test_validate_audio_rejects_bad_signatures_containers_rates_channels_and_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(storage_dir=tmp_path / "storage", max_media_duration_seconds=600.0)

    # Unsupported extension
    txt_file = tmp_path / "notes.txt"
    txt_file.write_bytes(b"hello world")
    with pytest.raises(ConversionStepError) as exc_ext:
        validate_audio_job_media_with_ffprobe(txt_file, input_extension=".txt", settings=settings)
    assert exc_ext.value.error_code == "UNSUPPORTED_INPUT_FORMAT"

    # Invalid signature
    bad_sig = tmp_path / "corrupt.mp3"
    bad_sig.write_bytes(b"NOT_AN_MP3_FILE" * 10)
    with pytest.raises(ConversionStepError) as exc_sig:
        validate_audio_job_media_with_ffprobe(bad_sig, input_extension=".mp3", settings=settings)
    assert exc_sig.value.error_code == "INVALID_MEDIA_CONTAINER"

    valid_mp3 = tmp_path / "probe.mp3"
    valid_mp3.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x10" + b"\x00" * 128)

    # Unsupported / unsafe container token (e.g. playlist / mismatch)
    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {"format": {"format_name": "hls,applehttp"}, "streams": []},
    )
    with pytest.raises(ConversionStepError) as exc_cnt:
        validate_audio_job_media_with_ffprobe(valid_mp3, input_extension=".mp3", settings=settings)
    assert exc_cnt.value.error_code == "INVALID_MEDIA_CONTAINER"

    # Container token mismatched with extension (FFprobe sees wav for .mp3)
    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {
            "format": {"format_name": "wav", "duration": "2.0"},
            "streams": [{"codec_type": "audio", "codec_name": "pcm_s16le", "sample_rate": "44100", "channels": 2}],
        },
    )
    with pytest.raises(ConversionStepError) as exc_mismatch:
        validate_audio_job_media_with_ffprobe(valid_mp3, input_extension=".mp3", settings=settings)
    assert exc_mismatch.value.error_code == "INVALID_MEDIA_CONTAINER"

    # Sample rate below 8000 Hz and above 384000 Hz rejected
    for bad_rate in (4000, 500000):
        monkeypatch.setattr(
            conversion_service,
            "_run_monitored_ffprobe",
            lambda *_a, rate=bad_rate, **_kw: {
                "format": {"format_name": "mp3", "duration": "10.0"},
                "streams": [
                    {
                        "codec_type": "audio",
                        "codec_name": "mp3",
                        "sample_rate": str(rate),
                        "channels": 2,
                    }
                ],
            },
        )
        with pytest.raises(ConversionStepError) as exc_sr:
            validate_audio_job_media_with_ffprobe(valid_mp3, input_extension=".mp3", settings=settings)
        assert exc_sr.value.error_code == "UNSUPPORTED_AUDIO_STREAM"

    # Channel count 0 and > 16 rejected
    for bad_ch in (0, 17):
        monkeypatch.setattr(
            conversion_service,
            "_run_monitored_ffprobe",
            lambda *_a, ch=bad_ch, **_kw: {
                "format": {"format_name": "mp3", "duration": "10.0"},
                "streams": [
                    {
                        "codec_type": "audio",
                        "codec_name": "mp3",
                        "sample_rate": "44100",
                        "channels": ch,
                    }
                ],
            },
        )
        with pytest.raises(ConversionStepError) as exc_ch:
            validate_audio_job_media_with_ffprobe(valid_mp3, input_extension=".mp3", settings=settings)
        assert exc_ch.value.error_code == "UNSUPPORTED_AUDIO_STREAM"

    # Duration > 600s rejected whether on container OR spoofed stream
    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {
            "format": {"format_name": "mp3", "duration": "10.0"},
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": "mp3",
                    "sample_rate": "44100",
                    "channels": 2,
                    "duration": "601.0",
                }
            ],
        },
    )
    with pytest.raises(ConversionStepError) as exc_dur:
        validate_audio_job_media_with_ffprobe(valid_mp3, input_extension=".mp3", settings=settings)
    assert exc_dur.value.error_code == "DURATION_EXCEEDED"


def test_validate_audio_flags_missing_or_unreliable_duration_without_assuming_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(storage_dir=tmp_path / "storage")
    valid_mp3 = tmp_path / "nodur.mp3"
    valid_mp3.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x10" + b"\x00" * 128)

    # Missing duration completely
    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {
            "format": {"format_name": "mp3"},
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": "mp3",
                    "sample_rate": "44100",
                    "channels": 2,
                }
            ],
        },
    )
    missing_info = validate_audio_job_media_with_ffprobe(
        valid_mp3, input_extension=".mp3", settings=settings
    )
    assert missing_info.duration_seconds is None
    assert missing_info.duration_reliable is False
    assert missing_info.duration_source == "missing"

    # Contradictory container (10s) vs stream (120s) flagged unreliable
    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {
            "format": {"format_name": "mp3", "duration": "10.0"},
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": "mp3",
                    "sample_rate": "44100",
                    "channels": 2,
                    "duration": "120.0",
                }
            ],
        },
    )
    mismatch_info = validate_audio_job_media_with_ffprobe(
        valid_mp3, input_extension=".mp3", settings=settings
    )
    assert mismatch_info.duration_reliable is False
    assert mismatch_info.duration_seconds == 120.0


def test_validate_audio_allows_4k_and_8k_video_with_valid_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = Settings(
        storage_dir=tmp_path / "storage",
        max_video_width=1920,
        max_video_height=1080,
    )

    # Real 4K synthetic video exceeds MP4 1080p cap but succeeds for audio validation
    mp4_4k = _synth_video_file(tmp_path, "uhd_4k.mp4", with_audio=True, size="3840x2160", duration=0.1)
    info_4k = validate_audio_job_media_with_ffprobe(
        mp4_4k, input_extension=".mp4", settings=settings
    )
    assert info_4k.media_kind == "video"
    assert info_4k.has_video_stream is True
    assert info_4k.audio_codec == "aac"

    # 8K video (7680x4320) accepted without triggering resolution check
    header_8k = tmp_path / "uhd_8k.mp4"
    header_8k.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128)
    monkeypatch.setattr(
        conversion_service,
        "_run_monitored_ffprobe",
        lambda *_a, **_kw: {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "12.0"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 7680, "height": 4320},
                {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2},
            ],
        },
    )
    info_8k = validate_audio_job_media_with_ffprobe(
        header_8k, input_extension=".mp4", settings=settings
    )
    assert info_8k.media_kind == "video"
    assert info_8k.audio_codec == "aac"
    assert info_8k.sample_rate == 48000
