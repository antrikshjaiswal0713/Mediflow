from typing import Literal

from pydantic import BaseModel, Field


class YouTubeInspectRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048, description="YouTube video URL to inspect")


MetadataStatus = Literal["available", "unavailable", "restricted", "timeout", "error"]


class YouTubeInspectResponse(BaseModel):
    video_id: str
    title: str | None = None
    author_name: str | None = None
    author_url: str | None = None
    thumbnail_url: str | None = None
    original_url: str
    watch_url: str
    embed_url: str
    metadata_status: MetadataStatus
    status_message: str
