from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    asc,
    desc,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


class JobStatus(StrEnum):
    QUEUED = "queued"
    VALIDATING = "validating"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


ACTIVE_JOB_STATUSES = frozenset({JobStatus.QUEUED, JobStatus.VALIDATING, JobStatus.PROCESSING})
TERMINAL_JOB_STATUSES = frozenset(
    {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.EXPIRED}
)

ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset({JobStatus.VALIDATING, JobStatus.CANCELLED}),
    JobStatus.VALIDATING: frozenset({JobStatus.PROCESSING, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.PROCESSING: frozenset({JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.COMPLETED: frozenset({JobStatus.EXPIRED}),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
    JobStatus.EXPIRED: frozenset(),
}


class UTCDateTime(TypeDecorator):
    """Store UTC datetimes in SQLite and always hydrate timezone-aware UTC datetimes."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class MediaJob(Base):
    __tablename__ = "media_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    media_kind: Mapped[str] = mapped_column(String(16), nullable=False)

    input_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    input_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    output_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    output_path: Mapped[str | None] = mapped_column(String(512), nullable=True)

    input_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    output_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_format: Mapped[str | None] = mapped_column(String(128), nullable=True)
    output_format: Mapped[str] = mapped_column(String(16), nullable=False)

    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    progress_percent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    owner_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    quality_preset: Mapped[str] = mapped_column(String(16), nullable=False)
    authorization_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'validating', 'processing', 'completed', 'failed', 'cancelled', 'expired')",
            name="ck_media_jobs_status",
        ),
        CheckConstraint(
            "media_kind IN ('video', 'audio')",
            name="ck_media_jobs_media_kind",
        ),
        CheckConstraint(
            "quality_preset IN ('High', 'Medium', 'Low')",
            name="ck_media_jobs_quality_preset",
        ),
        CheckConstraint("input_size_bytes > 0", name="ck_media_jobs_input_size_positive"),
        CheckConstraint(
            "progress_percent >= 0 AND progress_percent <= 100",
            name="ck_media_jobs_progress_range",
        ),
        Index("ix_media_jobs_owner_created", "owner_token_hash", desc("created_at")),
        Index("ix_media_jobs_status_created", "status", asc("created_at")),
        Index("ix_media_jobs_status_expires", "status", "expires_at"),
    )
