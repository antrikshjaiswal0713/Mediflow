from typing import Literal

from pydantic import BaseModel


class MediaProbeResponse(BaseModel):
    filename: str
    extension: str
    media_kind: Literal["video", "audio"]
    format_name: str
    format_long_name: str | None = None
    duration_seconds: float | None = None
    file_size_bytes: int
    video_codec: str | None = None
    audio_codec: str | None = None
    width: int | None = None
    height: int | None = None
    frame_rate: float | None = None
    audio_sample_rate: int | None = None
    video_stream_count: int
    audio_stream_count: int
    total_stream_count: int
