from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import inspect, text

from app.core.config import Settings
from app.db.database import init_database, session_scope
from app.models.job import JobStatus, MediaJob
from app.services.job_service import (
    InvalidJobTransitionError,
    create_job_record,
    get_owned_job,
    transition_job_status,
)


def test_database_init_is_idempotent_and_configures_pragmas(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage")

    engine1, factory1 = init_database(settings)
    try:
        with session_scope(factory1) as session:
            journal_mode = session.execute(text("PRAGMA journal_mode;")).scalar_one()
            busy_timeout = session.execute(text("PRAGMA busy_timeout;")).scalar_one()
            foreign_keys = session.execute(text("PRAGMA foreign_keys;")).scalar_one()

            assert str(journal_mode).lower() == "wal"
            assert int(busy_timeout) == 5000
            assert int(foreign_keys) == 1

            inspector = inspect(engine1)
            assert "media_jobs" in inspector.get_table_names()
            index_names = {idx["name"] for idx in inspector.get_indexes("media_jobs")}
            assert {
                "ix_media_jobs_owner_created",
                "ix_media_jobs_status_created",
                "ix_media_jobs_status_expires",
            }.issubset(index_names)
    finally:
        engine1.dispose()

    # Repeated initialization must succeed cleanly without duplicate-table errors
    engine2, _ = init_database(settings)
    try:
        assert settings.database_path.is_file()
        conn = sqlite3.connect(settings.database_path)
        conn.close()
    finally:
        engine2.dispose()


def test_job_creation_retrieval_and_state_transitions(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage")
    engine, factory = init_database(settings)

    try:
        with session_scope(factory) as session:
            created = create_job_record(
                session,
                job_id="11111111-1111-4111-8111-111111111111",
                owner_token_hash="a" * 64,
                media_kind="video",
                input_filename="clip.mp4",
                input_path="inputs/1111/clip.mp4",
                output_filename="clip_converted.mp4",
                input_size_bytes=1024,
                input_format="mp4",
                output_format="MP4",
                quality_preset="High",
                authorization_confirmed=True,
                output_ttl_minutes=60,
            )
            assert created.status == JobStatus.QUEUED.value

        with session_scope(factory) as session:
            fetched = get_owned_job(session, "11111111-1111-4111-8111-111111111111", "a" * 64)
            assert fetched.input_filename == "clip.mp4"

            validating = transition_job_status(
                session,
                fetched.id,
                (JobStatus.QUEUED,),
                JobStatus.VALIDATING,
            )
            assert validating.status == JobStatus.VALIDATING.value

            failed = transition_job_status(
                session,
                fetched.id,
                (JobStatus.VALIDATING,),
                JobStatus.FAILED,
                error_code="CONVERSION_NOT_IMPLEMENTED",
            )
            assert failed.status == JobStatus.FAILED.value

            # Terminal state cannot transition back to active states
            with pytest.raises(InvalidJobTransitionError):
                transition_job_status(
                    session,
                    fetched.id,
                    (JobStatus.FAILED,),
                    JobStatus.PROCESSING,
                )

            # Mismatched expected source state raises conditional transition error
            with pytest.raises(InvalidJobTransitionError):
                transition_job_status(
                    session,
                    fetched.id,
                    (JobStatus.QUEUED,),
                    JobStatus.CANCELLED,
                )
    finally:
        engine.dispose()
