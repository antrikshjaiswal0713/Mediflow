from datetime import datetime
from typing import Literal

from pydantic import BaseModel

JobStatusLiteral = Literal[
    "queued",
    "validating",
    "processing",
    "completed",
    "failed",
    "cancelled",
    "expired",
]


class JobResponse(BaseModel):
    id: str
    status: JobStatusLiteral
    media_kind: Literal["video", "audio"]
    input_filename: str
    output_filename: str | None = None
    input_size_bytes: int
    output_size_bytes: int | None = None
    input_format: str | None = None
    output_format: str
    quality_preset: Literal["High", "Medium", "Low"]
    duration_seconds: float | None = None
    progress_percent: int
    error_code: str | None = None
    error_message: str | None = None
    download_url: str | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    expires_at: datetime


class JobSummaryCounts(BaseModel):
    total: int = 0
    queued: int = 0
    validating: int = 0
    processing: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0
    expired: int = 0


class JobListResponse(BaseModel):
    summary: JobSummaryCounts
    items: list[JobResponse]
    limit: int
    offset: int
    total_matching: int
