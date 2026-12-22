import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.core.config import Settings, get_settings
from app.core.security import hash_client_token
from app.db.database import init_database, session_scope
from app.main import app
from app.models.job import JobStatus, MediaJob
from app.services import job_service
from app.services.job_service import (
    InvalidJobTransitionError,
    cancel_owned_job_concurrent,
    create_job_record,
)
from app.workers.job_worker import JobWorker

VALID_MP4_BYTES = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 256
TRUSTED_ORIGIN = "http://127.0.0.1:5173"


@pytest.mark.anyio
async def test_concurrent_submissions_enforce_durable_limit_and_release_reservations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Simultaneous POST /api/jobs requests cannot exceed worker_max_pending_jobs."""
    settings = Settings(
        storage_dir=tmp_path / "storage",
        worker_concurrency=1,
        worker_queue_max_size=2,
        worker_max_pending_jobs=2,
        worker_dispatch_interval_seconds=0.05,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    gate_entered = threading.Event()
    gate_release = threading.Event()
    original_validate = JobWorker._validate_job_inputs

    def slow_validate(self, owner_hash, auth_confirmed, input_path):
        gate_entered.set()
        gate_release.wait(timeout=5.0)
        return original_validate(self, owner_hash, auth_confirmed, input_path)

    monkeypatch.setattr(JobWorker, "_validate_job_inputs", slow_validate)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            async def submit_one(idx: int) -> httpx.Response:
                return await client.post(
                    "/api/jobs",
                    headers={"Origin": TRUSTED_ORIGIN},
                    files={"file": (f"conc_{idx}.mp4", VALID_MP4_BYTES, "video/mp4")},
                    data={
                        "output_format": "MP4",
                        "quality_preset": "High",
                        "authorization_confirmed": "true",
                    },
                )

            responses = await asyncio.gather(*(submit_one(i) for i in range(5)))
            statuses = [resp.status_code for resp in responses]
            assert statuses.count(202) == 2
            assert statuses.count(429) == 3

            worker: JobWorker = app.state.job_worker
            assert worker.reserved_count() == 0

            gate_release.set()

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with session_scope(app.state.db_session_factory) as session:
                    done = sum(
                        1
                        for row in session.scalars(select(MediaJob)).all()
                        if row.status == JobStatus.FAILED.value
                    )
                if done == 2:
                    break
                await asyncio.sleep(0.05)

            assert done == 2
            assert worker.reserved_count() == 0


@pytest.mark.anyio
async def test_admission_reservations_released_on_validation_db_failure_and_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Reservations and partial files are cleaned up on bad input, DB error, and cancel."""
    settings = Settings(
        storage_dir=tmp_path / "storage",
        worker_concurrency=1,
        worker_queue_max_size=1,
        worker_max_pending_jobs=1,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    async with app.router.lifespan_context(app):
        worker: JobWorker = app.state.job_worker
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Validation failures must not leak reservation or staged dir
            r_empty = await client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": ("empty.mp4", b"", "video/mp4")},
                data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
            )
            assert r_empty.status_code == 400
            assert worker.reserved_count() == 0
            assert list(settings.inputs_dir.rglob("*")) == []

            r_bad_sig = await client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": ("fake.mp4", b"not-valid-media" * 8, "video/mp4")},
                data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
            )
            assert r_bad_sig.status_code == 400
            assert worker.reserved_count() == 0
            assert list(settings.inputs_dir.rglob("*")) == []

            # 2. Client cancellation during upload streaming must clean up staged upload & reservation
            boundary = "----mediflow-cancel-test"
            header_part = (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="output_format"\r\n\r\nMP4\r\n'
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="quality_preset"\r\n\r\nHigh\r\n'
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="authorization_confirmed"\r\n\r\ntrue\r\n'
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; filename="stream.mp4"\r\n'
                "Content-Type: video/mp4\r\n\r\n"
            ).encode("utf-8")
            first_chunk_sent = asyncio.Event()

            async def slow_stream():
                yield header_part
                yield VALID_MP4_BYTES
                first_chunk_sent.set()
                await asyncio.sleep(5)

            upload_task = asyncio.create_task(
                client.post(
                    "/api/jobs",
                    headers={
                        "Origin": TRUSTED_ORIGIN,
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                    },
                    content=slow_stream(),
                )
            )
            await first_chunk_sent.wait()
            await asyncio.sleep(0.05)
            upload_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await upload_task

            assert worker.reserved_count() == 0
            assert list(settings.inputs_dir.rglob("*")) == []

            # 3. DB failure after upload staging must clean up staged dir & leave zero DB rows
            def fail_db_create(*args, **kwargs):
                raise OperationalError("INSERT", {}, Exception("simulated disk full"))

            monkeypatch.setattr("app.api.jobs.create_job_record", fail_db_create)
            transport_no_raise = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport_no_raise, base_url="http://testserver") as err_client:
                r_db_fail = await err_client.post(
                    "/api/jobs",
                    headers={"Origin": TRUSTED_ORIGIN},
                    files={"file": ("dbfail.mp4", VALID_MP4_BYTES, "video/mp4")},
                    data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
                )
            assert r_db_fail.status_code == 500
            assert worker.reserved_count() == 0
            assert list(settings.inputs_dir.rglob("*")) == []
            with session_scope(app.state.db_session_factory) as session:
                assert session.scalars(select(MediaJob)).all() == []

            monkeypatch.undo()

            # 4. Subsequent valid job is admitted cleanly because reservations were released
            r_ok = await client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": ("valid.mp4", VALID_MP4_BYTES, "video/mp4")},
                data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
            )
            assert r_ok.status_code == 202


def test_real_concurrent_wal_cancellations_and_worker_transitions(tmp_path: Path, monkeypatch):
    """
    Exercise real multi-threaded concurrency against SQLite WAL:
    - Cancel racing with worker queued -> validating -> failed
    - Cancel during paused validation
    - Two simultaneous cancellation requests
    Verify zero SQLITE_BUSY_SNAPSHOT HTTP 500s and consistent terminal states.
    """
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    engine, factory = init_database(settings)
    owner_token = "T" * 43
    owner_hash = hash_client_token(owner_token)

    try:
        # Case 1: Two simultaneous cancel calls behind a barrier on a queued job
        job_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        with session_scope(factory) as session:
            create_job_record(
                session,
                job_id=job_a,
                owner_token_hash=owner_hash,
                media_kind="video",
                input_filename="double_cancel.mp4",
                input_path=f"inputs/{job_a}/input.mp4",
                output_filename="double_cancel_converted.mp4",
                input_size_bytes=len(VALID_MP4_BYTES),
                input_format="mp4",
                output_format="MP4",
                quality_preset="High",
                authorization_confirmed=True,
                output_ttl_minutes=60,
            )

        barrier2 = threading.Barrier(2)

        def race_cancel():
            barrier2.wait(timeout=3.0)
            try:
                res = cancel_owned_job_concurrent(factory, job_a, owner_hash)
                return ("ok", res.status)
            except InvalidJobTransitionError:
                return ("409", "conflict")

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(race_cancel), pool.submit(race_cancel)]
            outcomes = sorted(f.result(timeout=5.0) for f in futures)

        assert outcomes == [("409", "conflict"), ("ok", "cancelled")]

        # Case 2: Cancel racing with worker claiming and running queued -> validating -> failed
        worker = JobWorker(session_factory=factory, settings=settings)
        worker_started_validating = threading.Event()
        allow_worker_finish = threading.Event()
        original_validate = JobWorker._validate_job_inputs

        def blocking_validate(self, o_hash, auth_ok, in_path):
            worker_started_validating.set()
            allow_worker_finish.wait(timeout=5.0)
            return original_validate(self, o_hash, auth_ok, in_path)

        monkeypatch.setattr(JobWorker, "_validate_job_inputs", blocking_validate)

        job_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        job_b_dir = settings.inputs_dir / job_b
        job_b_dir.mkdir(parents=True, exist_ok=True)
        (job_b_dir / "input.mp4").write_bytes(VALID_MP4_BYTES)
        with session_scope(factory) as session:
            create_job_record(
                session,
                job_id=job_b,
                owner_token_hash=owner_hash,
                media_kind="video",
                input_filename="mid_val_cancel.mp4",
                input_path=f"inputs/{job_b}/input.mp4",
                output_filename="mid_val_cancel_converted.mp4",
                input_size_bytes=len(VALID_MP4_BYTES),
                input_format="mp4",
                output_format="MP4",
                quality_preset="High",
                authorization_confirmed=True,
                output_ttl_minutes=60,
            )

        worker_thread = threading.Thread(target=worker._process_job_sync, args=(job_b,))
        worker_thread.start()
        assert worker_started_validating.wait(timeout=3.0)

        # Worker is in validating outside DB tx; real concurrent cancel runs via WAL
        cancel_res = cancel_owned_job_concurrent(factory, job_b, owner_hash)
        assert cancel_res.status == JobStatus.VALIDATING.value
        assert cancel_res.cancel_requested is True

        allow_worker_finish.set()
        worker_thread.join(timeout=5.0)

        with session_scope(factory) as session:
            final_b = session.get(MediaJob, job_b)
            assert final_b is not None
            assert final_b.status == JobStatus.CANCELLED.value
            assert final_b.error_code == "CANCELLED_BY_USER"

        # Case 3: Tight un-gated stress race across 15 jobs (worker thread vs API cancel thread)
        monkeypatch.setattr(JobWorker, "_validate_job_inputs", original_validate)
        for i in range(15):
            jid = f"cccccccc-cccc-4ccc-8ccc-{i:012d}"
            jdir = settings.inputs_dir / jid
            jdir.mkdir(parents=True, exist_ok=True)
            (jdir / "input.mp4").write_bytes(VALID_MP4_BYTES)
            with session_scope(factory) as session:
                create_job_record(
                    session,
                    job_id=jid,
                    owner_token_hash=owner_hash,
                    media_kind="video",
                    input_filename=f"race_{i}.mp4",
                    input_path=f"inputs/{jid}/input.mp4",
                    output_filename=f"race_{i}_converted.mp4",
                    input_size_bytes=len(VALID_MP4_BYTES),
                    input_format="mp4",
                    output_format="MP4",
                    quality_preset="High",
                    authorization_confirmed=True,
                    output_ttl_minutes=60,
                )

            race_barrier = threading.Barrier(2)

            def run_worker(job_id=jid):
                race_barrier.wait(timeout=3.0)
                worker._process_job_sync(job_id)

            def run_cancel(job_id=jid):
                race_barrier.wait(timeout=3.0)
                try:
                    cancel_owned_job_concurrent(factory, job_id, owner_hash)
                    return "ok"
                except InvalidJobTransitionError:
                    return "409"

            with ThreadPoolExecutor(max_workers=2) as pool:
                fw = pool.submit(run_worker)
                fc = pool.submit(run_cancel)
                fw.result(timeout=5.0)
                c_outcome = fc.result(timeout=5.0)

            assert c_outcome in {"ok", "409"}
            with session_scope(factory) as session:
                final_row = session.get(MediaJob, jid)
                assert final_row is not None
                assert final_row.status in {JobStatus.CANCELLED.value, JobStatus.FAILED.value}

            # Subsequent cancel on already-terminal job must return 409 and never overwrite terminal
            with pytest.raises(InvalidJobTransitionError):
                cancel_owned_job_concurrent(factory, jid, owner_hash)
    finally:
        engine.dispose()


def test_http_cancel_route_concurrent_race_returns_no_500s(tmp_path: Path, monkeypatch):
    """End-to-end HTTP POST /api/jobs/{id}/cancel during paused validation uses short WAL txs cleanly."""
    settings = Settings(
        storage_dir=tmp_path / "storage",
        worker_concurrency=1,
        worker_queue_max_size=4,
        worker_dispatch_interval_seconds=0.05,
        rate_limit_enabled=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings

    val_entered = threading.Event()
    val_release = threading.Event()
    original_validate = JobWorker._validate_job_inputs

    def paused_validate(self, o_hash, auth_ok, in_path):
        val_entered.set()
        val_release.wait(timeout=5.0)
        return original_validate(self, o_hash, auth_ok, in_path)

    monkeypatch.setattr(JobWorker, "_validate_job_inputs", paused_validate)

    with TestClient(app) as client:
        r_create = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("http_race.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={"output_format": "MP4", "quality_preset": "High", "authorization_confirmed": "true"},
        )
        assert r_create.status_code == 202
        job_id = r_create.json()["id"]
        assert val_entered.wait(timeout=3.0)

        r_cancel = client.post(
            f"/api/jobs/{job_id}/cancel",
            headers={"Origin": TRUSTED_ORIGIN},
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "validating"

        val_release.set()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            r_status = client.get(f"/api/jobs/{job_id}").json()
            if r_status["status"] == "cancelled":
                assert r_status["error_code"] == "CANCELLED_BY_USER"
                break
            time.sleep(0.03)
        else:
            raise AssertionError("Cancelled validating job never reached cancelled state.")
