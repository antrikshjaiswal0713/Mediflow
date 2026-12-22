from datetime import timedelta
from pathlib import Path
import threading
import time

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.core.config import Settings, get_settings
from app.core.security import hash_client_token
from app.db.database import init_database, session_scope
from app.main import app
from app.models.job import JobStatus, MediaJob, utc_now
from app.services.job_service import cancel_owned_job, create_job_record
from app.workers.job_worker import JobWorker

VALID_MP4_BYTES = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128
TRUSTED_ORIGIN = "http://127.0.0.1:5173"


def test_worker_durable_backlog_capacity_and_queue_refill(
    tmp_path: Path, monkeypatch
):
    """Verify worker_queue_max_size < worker_max_pending_jobs refills FIFO via DB dispatcher."""
    settings = Settings(
        storage_dir=tmp_path / "storage",
        worker_concurrency=1,
        worker_queue_max_size=2,
        worker_max_pending_jobs=4,
        worker_dispatch_interval_seconds=0.05,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    gate_entered = threading.Event()
    gate_release = threading.Event()
    original_validate = JobWorker._validate_job_inputs
    processed_order: list[str] = []

    def gated_validate(self, owner_hash, auth_confirmed, input_path):
        # Hold the first job in validating while remaining submissions fill the durable backlog
        if not gate_entered.is_set():
            gate_entered.set()
            gate_release.wait(timeout=5.0)
        return original_validate(self, owner_hash, auth_confirmed, input_path)

    monkeypatch.setattr(JobWorker, "_validate_job_inputs", gated_validate)

    with TestClient(app) as client:
        submitted_ids: list[str] = []
        # Job 1 starts validating and pauses at gate
        r1 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("job1.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r1.status_code == 202
        submitted_ids.append(r1.json()["id"])
        assert gate_entered.wait(timeout=2.0)

        # Jobs 2..4 fill durable pending backlog up to worker_max_pending_jobs=4 even though queue_max_size=2
        for idx in range(2, 5):
            res = client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": (f"job{idx}.mp4", VALID_MP4_BYTES, "video/mp4")},
                data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
            )
            assert res.status_code == 202
            submitted_ids.append(res.json()["id"])

        # 5th submission exceeds genuine durable backlog capacity (4) -> HTTP 429
        r_full = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("job5.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r_full.status_code == 429
        assert "retry-after" in r_full.headers

        # Release gate so dispatcher refills jobs 2..4 and completes all in FIFO order
        gate_release.set()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            listing = client.get("/api/jobs?limit=10").json()
            if listing["summary"]["failed"] == 4:
                break
            time.sleep(0.05)

        assert listing["summary"]["failed"] == 4
        with session_scope(app.state.db_session_factory) as session:
            rows = session.scalars(
                select(MediaJob).order_by(MediaJob.started_at.asc())
            ).all()
            processed_order = [r.id for r in rows]
        assert processed_order == submitted_ids

        # Once backlog drained, a 5th submission is accepted cleanly
        r5_retry = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("job5.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r5_retry.status_code == 202


def test_queued_job_cancellation_before_worker_execution(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    engine, factory = init_database(settings)
    owner_hash = hash_client_token("A" * 43)

    try:
        with session_scope(factory) as session:
            create_job_record(
                session,
                job_id="22222222-2222-4222-8222-222222222222",
                owner_token_hash=owner_hash,
                media_kind="video",
                input_filename="queued.mp4",
                input_path="inputs/22222222-2222-4222-8222-222222222222/input.mp4",
                output_filename="queued_converted.mp4",
                input_size_bytes=256,
                input_format="mp4",
                output_format="MP4",
                quality_preset="High",
                authorization_confirmed=True,
                output_ttl_minutes=60,
            )

        with session_scope(factory) as session:
            cancelled = cancel_owned_job(
                session,
                "22222222-2222-4222-8222-222222222222",
                owner_hash,
            )
            assert cancelled.status == JobStatus.CANCELLED.value
            assert cancelled.error_code == "CANCELLED_BY_USER"

        # Worker processing a pre-cancelled job skips cleanly without failing it
        worker = JobWorker(session_factory=factory, settings=settings)
        worker._process_job_sync("22222222-2222-4222-8222-222222222222")
        with session_scope(factory) as session:
            job = session.get(MediaJob, "22222222-2222-4222-8222-222222222222")
            assert job is not None
            assert job.status == JobStatus.CANCELLED.value
    finally:
        engine.dispose()


def test_worker_respects_cancel_requested_during_validating(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    engine, factory = init_database(settings)
    job_id = "33333333-3333-4333-8333-333333333333"
    input_dir = settings.inputs_dir / job_id
    input_dir.mkdir(parents=True, exist_ok=True)
    input_file = input_dir / "input.mp4"
    input_file.write_bytes(VALID_MP4_BYTES)

    try:
        with session_scope(factory) as session:
            job = create_job_record(
                session,
                job_id=job_id,
                owner_token_hash="b" * 64,
                media_kind="video",
                input_filename="race.mp4",
                input_path=f"inputs/{job_id}/input.mp4",
                output_filename="race_converted.mp4",
                input_size_bytes=len(VALID_MP4_BYTES),
                input_format="mp4",
                output_format="MP4",
                quality_preset="High",
                authorization_confirmed=True,
                output_ttl_minutes=60,
            )
            # Simulate cancel_requested flag set concurrently before worker validates
            job.cancel_requested = True

        worker = JobWorker(session_factory=factory, settings=settings)
        worker._process_job_sync(job_id)

        with session_scope(factory) as session:
            updated = session.get(MediaJob, job_id)
            assert updated is not None
            assert updated.status == JobStatus.CANCELLED.value
            assert updated.error_code == "CANCELLED_BY_USER"
    finally:
        engine.dispose()


def test_startup_recovery_and_graceful_shutdown(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    engine, factory = init_database(settings)

    val_id = "44444444-4444-4444-8444-444444444444"
    proc_id = "55555555-5555-4555-8555-555555555555"
    queued_id = "66666666-6666-4666-8666-666666666666"
    done_id = "77777777-7777-4777-8777-777777777777"

    # Create preserved storage dir for interrupted job
    interrupted_dir = settings.inputs_dir / val_id
    interrupted_dir.mkdir(parents=True, exist_ok=True)
    interrupted_file = interrupted_dir / "keep.mp4"
    interrupted_file.write_bytes(VALID_MP4_BYTES)

    queued_dir = settings.inputs_dir / queued_id
    queued_dir.mkdir(parents=True, exist_ok=True)
    queued_file = queued_dir / "queued.mp4"
    queued_file.write_bytes(VALID_MP4_BYTES)

    try:
        now = utc_now()
        with session_scope(factory) as session:
            for jid, st, rel in [
                (val_id, JobStatus.VALIDATING.value, f"inputs/{val_id}/keep.mp4"),
                (proc_id, JobStatus.PROCESSING.value, None),
                (queued_id, JobStatus.QUEUED.value, f"inputs/{queued_id}/queued.mp4"),
                (done_id, JobStatus.COMPLETED.value, None),
            ]:
                session.add(
                    MediaJob(
                        id=jid,
                        status=st,
                        media_kind="video",
                        input_filename="recover.mp4",
                        input_path=rel,
                        output_filename="recover_converted.mp4",
                        output_path=None,
                        input_size_bytes=len(VALID_MP4_BYTES),
                        output_size_bytes=None,
                        input_format="mp4",
                        output_format="MP4",
                        duration_seconds=None,
                        progress_percent=0,
                        error_code=None,
                        owner_token_hash="c" * 64,
                        quality_preset="High",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        error_message=None,
                        created_at=now,
                        updated_at=now,
                        started_at=None,
                        completed_at=None,
                        expires_at=now + timedelta(minutes=60),
                    )
                )
    finally:
        engine.dispose()

    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app):
        # Lifespan ran startup recovery and started worker
        import time
        time.sleep(0.2)

        with session_scope(app.state.db_session_factory) as session:
            j_val = session.get(MediaJob, val_id)
            j_proc = session.get(MediaJob, proc_id)
            j_queued = session.get(MediaJob, queued_id)
            j_done = session.get(MediaJob, done_id)

            assert j_val.status == JobStatus.FAILED.value
            assert j_val.error_code == "WORKER_INTERRUPTED"
            assert j_proc.status == JobStatus.FAILED.value
            assert j_proc.error_code == "WORKER_INTERRUPTED"
            assert j_done.status == JobStatus.COMPLETED.value
            # Queued stub job was re-enqueued and reached FFprobe validation in M6.3
            assert j_queued.status == JobStatus.FAILED.value
            assert j_queued.error_code == "INVALID_MEDIA_CONTAINER"

    # Lifespan exited cleanly; interrupted files were NOT deleted blindly
    assert interrupted_file.exists()
    assert app.state.job_worker is None


def test_startup_recovery_overflow_fifo_and_refill(tmp_path: Path):
    """Startup with more queued DB jobs than worker_queue_max_size must not block and refills FIFO."""
    settings = Settings(
        storage_dir=tmp_path / "storage",
        worker_concurrency=1,
        worker_queue_max_size=2,
        worker_max_pending_jobs=10,
        worker_dispatch_interval_seconds=0.05,
        rate_limit_enabled=False,
    )
    engine, factory = init_database(settings)
    queued_ids = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 7)]

    try:
        base_time = utc_now()
        with session_scope(factory) as session:
            for idx, jid in enumerate(queued_ids):
                job_dir = settings.inputs_dir / jid
                job_dir.mkdir(parents=True, exist_ok=True)
                (job_dir / "input.mp4").write_bytes(VALID_MP4_BYTES)
                ts = base_time + timedelta(seconds=idx)
                session.add(
                    MediaJob(
                        id=jid,
                        status=JobStatus.QUEUED.value,
                        media_kind="video",
                        input_filename=f"overflow_{idx}.mp4",
                        input_path=f"inputs/{jid}/input.mp4",
                        output_filename=f"overflow_{idx}_converted.mp4",
                        output_path=None,
                        input_size_bytes=len(VALID_MP4_BYTES),
                        output_size_bytes=None,
                        input_format="mp4",
                        output_format="MP4",
                        duration_seconds=None,
                        progress_percent=0,
                        error_code=None,
                        owner_token_hash="d" * 64,
                        quality_preset="High",
                        authorization_confirmed=True,
                        cancel_requested=False,
                        error_message=None,
                        created_at=ts,
                        updated_at=ts,
                        started_at=None,
                        completed_at=None,
                        expires_at=ts + timedelta(minutes=60),
                    )
                )
    finally:
        engine.dispose()

    execution_log: list[str] = []
    original_process = JobWorker._process_job_sync

    def spy_process(self, job_id: str) -> None:
        execution_log.append(job_id)
        original_process(self, job_id)

    app.dependency_overrides[get_settings] = lambda: settings
    try:
        JobWorker._process_job_sync = spy_process
        with TestClient(app):
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with session_scope(app.state.db_session_factory) as session:
                    done_count = sum(
                        1
                        for row in session.scalars(select(MediaJob)).all()
                        if row.status == JobStatus.FAILED.value
                        and row.error_code == "INVALID_MEDIA_CONTAINER"
                    )
                if done_count == len(queued_ids):
                    break
                time.sleep(0.05)

            assert done_count == len(queued_ids)
            assert execution_log == queued_ids
            assert len(set(execution_log)) == len(queued_ids)
    finally:
        JobWorker._process_job_sync = original_process


def test_worker_handles_unexpected_exceptions_and_db_errors_without_stopping_pool(
    tmp_path: Path, monkeypatch
):
    """OSError, RuntimeError, and SQLAlchemyError must not kill workers or leak exception text."""
    settings = Settings(
        storage_dir=tmp_path / "storage",
        worker_concurrency=1,
        worker_queue_max_size=5,
        worker_dispatch_interval_seconds=0.05,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    original_validate = JobWorker._validate_job_inputs
    call_count = 0

    def flaky_validate(self, owner_hash, auth_confirmed, input_path):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise OSError("secret/internal/disk failure details")
        if call_count == 2:
            raise RuntimeError("secret runtime traceback details")
        return original_validate(self, owner_hash, auth_confirmed, input_path)

    monkeypatch.setattr(JobWorker, "_validate_job_inputs", flaky_validate)

    with TestClient(app) as client:
        job_ids = []
        for idx in range(3):
            res = client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": (f"err_{idx}.mp4", VALID_MP4_BYTES, "video/mp4")},
                data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
            )
            assert res.status_code == 202
            job_ids.append(res.json()["id"])

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            listing = client.get("/api/jobs?limit=10").json()
            if listing["summary"]["failed"] == 3:
                break
            time.sleep(0.05)

        j1 = client.get(f"/api/jobs/{job_ids[0]}").json()
        j2 = client.get(f"/api/jobs/{job_ids[1]}").json()
        j3 = client.get(f"/api/jobs/{job_ids[2]}").json()

        assert j1["status"] == "failed"
        assert j1["error_code"] == "INTERNAL_PROCESSING_ERROR"
        assert "secret" not in (j1["error_message"] or "")
        assert j2["status"] == "failed"
        assert j2["error_code"] == "INTERNAL_PROCESSING_ERROR"
        assert "secret" not in (j2["error_message"] or "")
        # Staged inputs preserved for diagnosis on internal processing failures
        assert list(settings.inputs_dir.rglob("*.mp4"))
        # Worker pool remains healthy and processes 3rd job through M6.3 FFprobe check
        assert j3["status"] == "failed"
        assert j3["error_code"] == "INVALID_MEDIA_CONTAINER"

    # Also verify SQLAlchemyError during worker processing is caught cleanly without crashing loop
    engine, factory = init_database(settings)
    try:
        worker = JobWorker(session_factory=factory, settings=settings)

        def fail_transition(*args, **kwargs):
            raise OperationalError("SELECT 1", {}, Exception("simulated db lock"))

        monkeypatch.setattr("app.workers.job_worker.transition_job_status", fail_transition)
        worker._process_job_sync("99999999-9999-4999-8999-999999999999")
    finally:
        engine.dispose()


def test_graceful_shutdown_waits_for_worker_thread_before_engine_dispose(
    tmp_path: Path, monkeypatch
):
    """Worker thread in flight must finish cleanly before engine.dispose() runs during shutdown."""
    settings = Settings(
        storage_dir=tmp_path / "storage",
        worker_concurrency=1,
        worker_queue_max_size=1,
        worker_max_pending_jobs=5,
        worker_dispatch_interval_seconds=0.05,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    thread_started = threading.Event()
    allow_thread_exit = threading.Event()
    thread_exited = threading.Event()
    events_timeline: list[str] = []

    original_validate = JobWorker._validate_job_inputs

    def slow_validate(self, owner_hash, auth_confirmed, input_path):
        thread_started.set()
        allow_thread_exit.wait(timeout=5.0)
        try:
            return original_validate(self, owner_hash, auth_confirmed, input_path)
        finally:
            thread_exited.set()
            events_timeline.append("worker_thread_exited")

    monkeypatch.setattr(JobWorker, "_validate_job_inputs", slow_validate)

    engine_dispose_hooks_installed = False
    job1_id = ""
    job2_id = ""

    with TestClient(app) as client:
        orig_dispose = app.state.db_engine.dispose

        def spy_dispose():
            events_timeline.append("engine_disposed")
            assert thread_exited.is_set(), "engine.dispose() ran while worker thread was still active!"
            return orig_dispose()

        app.state.db_engine.dispose = spy_dispose
        engine_dispose_hooks_installed = True

        r1 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("active.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        r2 = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("queued.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        job1_id = r1.json()["id"]
        job2_id = r2.json()["id"]
        assert thread_started.wait(timeout=2.0)

        # Allow the active worker thread to exit slightly after context exit begins shutdown
        releaser = threading.Timer(0.1, allow_thread_exit.set)
        releaser.start()

    assert engine_dispose_hooks_installed is True
    assert events_timeline == ["worker_thread_exited", "engine_disposed"]

    # Interrupted active job stayed validating -> next restart recovers it to WORKER_INTERRUPTED;
    # unstarted queued job stayed queued -> next restart processes it normally.
    monkeypatch.setattr(JobWorker, "_validate_job_inputs", original_validate)
    with TestClient(app):
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with session_scope(app.state.db_session_factory) as session:
                j1 = session.get(MediaJob, job1_id)
                j2 = session.get(MediaJob, job2_id)
                if j1 and j2 and j1.status == "failed" and j2.status == "failed":
                    assert j1.error_code == "WORKER_INTERRUPTED"
                    assert j2.error_code == "INVALID_MEDIA_CONTAINER"
                    break
            time.sleep(0.05)
        else:
            raise AssertionError("Restart did not recover interrupted and queued jobs cleanly.")
