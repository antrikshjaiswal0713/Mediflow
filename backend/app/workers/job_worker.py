import asyncio
import logging
from pathlib import Path
import threading
import uuid

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.database import session_scope
from app.models.job import JobStatus, MediaJob, TERMINAL_JOB_STATUSES, utc_now
from app.services.conversion_service import (
    ConversionCancelledError,
    ConversionInterruptedError,
    ConversionStepError,
    execute_mp3_conversion_job,
    execute_mp4_conversion_job,
    validate_audio_job_media_with_ffprobe,
    validate_job_media_with_ffprobe,
)
from app.services.job_service import (
    InvalidJobTransitionError,
    StorageCleanupError,
    cleanup_job_directories,
    count_pending_jobs,
    fetch_eligible_queued_job_ids,
    resolve_safe_input_file,
    strict_cleanup_job_directories,
    transition_job_status,
    update_job_progress,
)

logger = logging.getLogger("mediflow.worker")


class QueueFullError(Exception):
    """Raised when the bounded in-process job queue is at capacity."""


class WorkerUnavailableError(Exception):
    """Raised when the worker is stopped or shutting down and cannot admit new jobs."""


class JobWorker:
    """
    Bounded in-process asyncio background worker with DB-backed queue refill.

    Separates:
    - `worker_queue_max_size`: bounded in-memory asyncio.Queue buffer.
    - `worker_max_pending_jobs`: durable SQLite pending backlog (`queued` + `validating`
      + `processing` + active in-flight upload admission reservations).

    Note: In-process reservations and dispatcher state coordinate within a single
    application process and do not coordinate across multiple worker processes.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._queue: asyncio.Queue[str | None] = asyncio.Queue(
            maxsize=settings.worker_queue_max_size
        )
        self._tasks: list[asyncio.Task[None]] = []
        self._dispatcher_task: asyncio.Task[None] | None = None
        self._tracked_jobs: set[str] = set()
        self._active_reservations: set[str] = set()
        self._admission_lock = asyncio.Lock()
        self._dispatch_wakeup = asyncio.Event()
        self._stop_event = threading.Event()
        self._running = False
        self._stopping = False

    @property
    def max_queue_size(self) -> int:
        return self._settings.worker_queue_max_size

    @property
    def max_pending_jobs(self) -> int:
        return self._settings.worker_max_pending_jobs

    def is_accepting_admissions(self) -> bool:
        return self._running and not self._stopping

    def pending_count(self) -> int:
        return len(self._tracked_jobs)

    def reserved_count(self) -> int:
        return len(self._active_reservations)

    def has_capacity(self) -> bool:
        return not self._queue.full()

    def _count_pending_jobs_sync(self) -> int:
        with session_scope(self._session_factory) as session:
            return count_pending_jobs(session)

    def _fetch_eligible_sync(self, exclude_ids: tuple[str, ...], limit: int) -> list[str]:
        with session_scope(self._session_factory) as session:
            return fetch_eligible_queued_job_ids(
                session,
                exclude_ids=exclude_ids,
                limit=limit,
            )

    async def try_reserve_admission(self) -> str | None:
        """
        Atomically reserve one pending-job admission slot before streaming an upload.

        Returns a reservation ID string if capacity permits, or `None` when the
        durable pending-job backlog limit has been reached.
        """
        async with self._admission_lock:
            if not self.is_accepting_admissions():
                raise WorkerUnavailableError("Background job worker is not accepting jobs.")
            active_db_pending = await asyncio.to_thread(self._count_pending_jobs_sync)
            total_pending = active_db_pending + len(self._active_reservations)
            if total_pending >= self._settings.worker_max_pending_jobs:
                return None
            reservation_id = uuid.uuid4().hex
            self._active_reservations.add(reservation_id)
            return reservation_id

    def release_admission(self, reservation_id: str | None) -> None:
        """Release an in-flight admission reservation synchronously (cancel-safe)."""
        if reservation_id:
            self._active_reservations.discard(reservation_id)

    def notify_dispatcher(self) -> None:
        """Wake the database dispatcher to pull newly persisted queued jobs."""
        if self._running and not self._stopping:
            self._dispatch_wakeup.set()

    def start(self, initial_job_ids: list[str] | None = None) -> None:
        if self._running:
            return
        self._running = True
        self._stopping = False
        self._stop_event.clear()
        self._queue = asyncio.Queue(maxsize=self._settings.worker_queue_max_size)
        self._tracked_jobs.clear()
        self._active_reservations.clear()
        self._dispatch_wakeup.clear()

        if initial_job_ids:
            for job_id in initial_job_ids:
                if not self.has_capacity():
                    logger.warning(
                        "startup_recovery_queue_capacity_reached",
                        extra={
                            "job_id": job_id,
                            "max_size": self._settings.worker_queue_max_size,
                        },
                    )
                    break
                self.enqueue(job_id)

        for idx in range(self._settings.worker_concurrency):
            task = asyncio.create_task(
                self._worker_loop(worker_index=idx),
                name=f"mediflow-job-worker-{idx}",
            )
            self._tasks.append(task)

        self._dispatcher_task = asyncio.create_task(
            self._dispatcher_loop(),
            name="mediflow-job-dispatcher",
        )
        # Ensure dispatcher checks SQLite right away for any remaining queued jobs.
        self._dispatch_wakeup.set()

    def enqueue(self, job_id: str) -> None:
        if not self._running or self._stopping:
            raise RuntimeError("Job worker is not running.")
        if job_id in self._tracked_jobs:
            return
        if not self.has_capacity():
            raise QueueFullError("Job queue capacity reached.")
        try:
            self._queue.put_nowait(job_id)
            self._tracked_jobs.add(job_id)
        except asyncio.QueueFull as exc:
            raise QueueFullError("Job queue capacity reached.") from exc

    async def stop(self) -> None:
        if not self._running and not self._tasks and self._dispatcher_task is None:
            return

        self._running = False
        self._stopping = True
        self._stop_event.set()
        self._dispatch_wakeup.set()

        # 1. Stop the dispatcher before draining or signalling workers.
        if self._dispatcher_task is not None:
            if not self._dispatcher_task.done():
                self._dispatcher_task.cancel()
            await asyncio.gather(self._dispatcher_task, return_exceptions=True)
            self._dispatcher_task = None

        # 2. Drain unstarted queued IDs (they remain durably queued in SQLite).
        while True:
            try:
                queued_id = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if queued_id is not None:
                self._tracked_jobs.discard(queued_id)
            self._queue.task_done()

        # 3. Push one shutdown sentinel per still-alive worker so in-flight threads
        #    terminate subprocesses, exit cleanly, and release SQLAlchemy sessions
        #    before engine disposal.
        live_workers = sum(1 for task in self._tasks if not task.done())
        for _ in range(live_workers):
            await self._queue.put(None)

        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        self._tasks.clear()
        self._tracked_jobs.clear()
        self._active_reservations.clear()

    async def _fill_queue_from_db(self) -> int:
        if not self._running or self._stopping:
            return 0
        free_slots = self._settings.worker_queue_max_size - self._queue.qsize()
        if free_slots <= 0:
            return 0

        exclude_snapshot = tuple(self._tracked_jobs)
        candidate_ids = await asyncio.to_thread(
            self._fetch_eligible_sync,
            exclude_snapshot,
            free_slots,
        )
        if not self._running or self._stopping or not candidate_ids:
            return 0

        dispatched = 0
        for job_id in candidate_ids:
            if self._queue.full() or self._stopping:
                break
            if job_id in self._tracked_jobs:
                continue
            self._queue.put_nowait(job_id)
            self._tracked_jobs.add(job_id)
            dispatched += 1
        return dispatched

    async def _dispatcher_loop(self) -> None:
        logger.info("job_dispatcher_started")
        try:
            while self._running and not self._stopping:
                self._dispatch_wakeup.clear()
                try:
                    await self._fill_queue_from_db()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error(
                        "job_dispatcher_error",
                        extra={"error_type": type(exc).__name__},
                    )

                if self._stopping or not self._running:
                    break

                try:
                    await asyncio.wait_for(
                        self._dispatch_wakeup.wait(),
                        timeout=self._settings.worker_dispatch_interval_seconds,
                    )
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            pass
        finally:
            logger.info("job_dispatcher_stopped")

    async def _worker_loop(self, worker_index: int) -> None:
        logger.info("job_worker_started", extra={"worker_index": worker_index})
        try:
            while True:
                job_id = await self._queue.get()
                if job_id is None:
                    self._queue.task_done()
                    break

                try:
                    if not self._stopping:
                        await asyncio.to_thread(self._process_job_sync, job_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error(
                        "job_worker_unhandled_error",
                        extra={"job_id": job_id, "error_type": type(exc).__name__},
                    )
                finally:
                    self._tracked_jobs.discard(job_id)
                    self._queue.task_done()
                    self._dispatch_wakeup.set()
        except asyncio.CancelledError:
            logger.info("job_worker_cancelled", extra={"worker_index": worker_index})
            raise
        finally:
            logger.info("job_worker_stopped", extra={"worker_index": worker_index})

    def _validate_job_inputs(
        self,
        owner_hash: str | None,
        auth_confirmed: bool,
        input_path: str | None,
    ) -> tuple[bool, Path | None]:
        if not owner_hash or not auth_confirmed:
            return False, None
        return True, resolve_safe_input_file(self._settings, input_path)

    def _recover_failed_worker_job(self, job_id: str) -> None:
        """Persist a safe terminal state in a fresh session if post-claim processing raises."""
        terminal_values = {state.value for state in TERMINAL_JOB_STATUSES}
        recovered_cancelled = False
        try:
            with session_scope(self._session_factory) as session:
                current = session.get(MediaJob, job_id)
                if current is None or current.status in terminal_values:
                    return
                source_status = JobStatus(current.status)
                if current.cancel_requested:
                    transition_job_status(
                        session,
                        job_id,
                        (source_status,),
                        JobStatus.CANCELLED,
                        now=utc_now(),
                        error_code="CANCELLED_BY_USER",
                        error_message="Job cancelled by user request.",
                        completed_at=utc_now(),
                    )
                    recovered_cancelled = True
                else:
                    try:
                        transition_job_status(
                            session,
                            job_id,
                            (source_status,),
                            JobStatus.FAILED,
                            now=utc_now(),
                            require_not_cancelled=True,
                            error_code="INTERNAL_PROCESSING_ERROR",
                            error_message="An internal processing error occurred while preparing the job.",
                            completed_at=utc_now(),
                        )
                    except InvalidJobTransitionError:
                        session.expire_all()
                        refreshed = session.get(MediaJob, job_id)
                        if (
                            refreshed is not None
                            and refreshed.cancel_requested
                            and refreshed.status not in terminal_values
                        ):
                            transition_job_status(
                                session,
                                job_id,
                                (JobStatus(refreshed.status),),
                                JobStatus.CANCELLED,
                                now=utc_now(),
                                error_code="CANCELLED_BY_USER",
                                error_message="Job cancelled by user request.",
                                completed_at=utc_now(),
                            )
                            recovered_cancelled = True
        except (SQLAlchemyError, InvalidJobTransitionError) as db_exc:
            logger.error(
                "job_worker_failure_recovery_error",
                extra={"job_id": job_id, "error_type": type(db_exc).__name__},
            )
            return

        if recovered_cancelled:
            cleanup_job_directories(
                self._settings,
                job_id,
                remove_inputs=True,
                remove_work=True,
                remove_outputs=True,
            )
        else:
            cleanup_job_directories(
                self._settings,
                job_id,
                remove_work=True,
                remove_outputs=True,
            )

    def _is_job_cancel_requested(self, job_id: str) -> bool:
        try:
            with session_scope(self._session_factory) as session:
                row = session.get(MediaJob, job_id)
                return bool(row is not None and row.cancel_requested)
        except SQLAlchemyError:
            return False

    def _persist_terminal_failure(
        self,
        job_id: str,
        *,
        from_states: tuple[JobStatus, ...],
        error_code: str,
        error_message: str,
    ) -> None:
        """Commit terminal failure unless cancelled concurrently, in which case mark cancelled."""
        try:
            with session_scope(self._session_factory) as session:
                try:
                    self._mark_failed(
                        session,
                        job_id,
                        from_states=from_states,
                        error_code=error_code,
                        error_message=error_message,
                    )
                    return
                except InvalidJobTransitionError:
                    pass

            with session_scope(self._session_factory) as session:
                current = session.get(MediaJob, job_id)
                if (
                    current is not None
                    and current.cancel_requested
                    and current.status in {s.value for s in from_states}
                ):
                    self._mark_cancelled(session, job_id, from_states=(JobStatus(current.status),))
        except SQLAlchemyError as db_exc:
            logger.error(
                "job_worker_terminal_persist_error",
                extra={"job_id": job_id, "error_type": type(db_exc).__name__},
            )

    def _persist_cancelled(self, job_id: str, *, from_states: tuple[JobStatus, ...]) -> None:
        try:
            with session_scope(self._session_factory) as session:
                self._mark_cancelled(session, job_id, from_states=from_states)
        except SQLAlchemyError as db_exc:
            logger.error(
                "job_worker_cancel_persist_error",
                extra={"job_id": job_id, "error_type": type(db_exc).__name__},
            )

    def _process_job_sync(self, job_id: str) -> None:
        """
        Execute Milestone 6.3 secure MP4 conversion lifecycle with short SQLite transactions:
        1. Commit queued -> validating.
        2. Validate file & FFprobe metadata outside DB transaction.
        3. Commit validating -> processing.
        4. Convert via FFmpeg (-progress pipe:1) & verify output outside DB transaction.
        5. Atomically finalize processing -> completed (100%) and clean temporary staging.
        """
        # Tx 1: Claim queued -> validating atomically
        try:
            with session_scope(self._session_factory) as session:
                now = utc_now()
                try:
                    job = transition_job_status(
                        session,
                        job_id,
                        (JobStatus.QUEUED,),
                        JobStatus.VALIDATING,
                        now=now,
                        started_at=now,
                    )
                except InvalidJobTransitionError:
                    logger.info(
                        "job_worker_skipped_non_queued",
                        extra={"job_id": job_id},
                    )
                    return

                owner_hash = job.owner_token_hash
                auth_confirmed = bool(job.authorization_confirmed)
                input_path = job.input_path
                input_format = job.input_format or ""
                output_format = job.output_format
                quality_preset = job.quality_preset
                initial_cancel = bool(job.cancel_requested)
        except SQLAlchemyError as exc:
            logger.error(
                "job_worker_claim_database_error",
                extra={"job_id": job_id, "error_type": type(exc).__name__},
            )
            return

        try:
            if initial_cancel:
                cleanup_job_directories(
                    self._settings, job_id, remove_inputs=True, remove_work=True
                )
                self._persist_cancelled(job_id, from_states=(JobStatus.VALIDATING,))
                return

            if self._stop_event.is_set():
                return

            metadata_ok, staged_file = self._validate_job_inputs(
                owner_hash, auth_confirmed, input_path
            )

            if self._stop_event.is_set():
                return

            if not metadata_ok:
                cleanup_job_directories(
                    self._settings, job_id, remove_inputs=True, remove_work=True
                )
                self._persist_terminal_failure(
                    job_id,
                    from_states=(JobStatus.VALIDATING,),
                    error_code="INVALID_JOB_METADATA",
                    error_message="Job ownership or authorization metadata is invalid.",
                )
                return

            if staged_file is None:
                cleanup_job_directories(
                    self._settings, job_id, remove_work=True
                )
                self._persist_terminal_failure(
                    job_id,
                    from_states=(JobStatus.VALIDATING,),
                    error_code="INPUT_FILE_UNAVAILABLE",
                    error_message="Uploaded media file could not be verified in staging.",
                )
                return

            canonical_output_format = (output_format or "").strip().upper()
            if canonical_output_format not in {"MP4", "MP3"}:
                cleanup_job_directories(
                    self._settings, job_id, remove_inputs=True, remove_work=True
                )
                self._persist_terminal_failure(
                    job_id,
                    from_states=(JobStatus.VALIDATING,),
                    error_code="UNSUPPORTED_OUTPUT_FORMAT",
                    error_message="Only MP4 and MP3 output conversions are supported in Milestone 6.4.3.",
                )
                return

            input_ext = f".{input_format.lstrip('.').lower()}" if input_format else staged_file.suffix.lower()

            validated_video = None
            validated_audio = None
            try:
                if canonical_output_format == "MP4":
                    validated_video = validate_job_media_with_ffprobe(
                        staged_file,
                        input_extension=input_ext,
                        settings=self._settings,
                        stop_event=self._stop_event,
                        should_cancel=lambda: self._is_job_cancel_requested(job_id),
                    )
                    validated_format_name = validated_video.format_name
                    validated_duration = validated_video.duration_seconds
                else:
                    validated_audio = validate_audio_job_media_with_ffprobe(
                        staged_file,
                        input_extension=input_ext,
                        settings=self._settings,
                        stop_event=self._stop_event,
                        should_cancel=lambda: self._is_job_cancel_requested(job_id),
                    )
                    validated_format_name = validated_audio.format_name
                    validated_duration = (
                        validated_audio.duration_seconds
                        if validated_audio.duration_reliable
                        else None
                    )
            except ConversionInterruptedError:
                return
            except ConversionCancelledError:
                cleanup_job_directories(
                    self._settings, job_id, remove_inputs=True, remove_work=True
                )
                self._persist_cancelled(job_id, from_states=(JobStatus.VALIDATING,))
                return
            except ConversionStepError as step_err:
                cleanup_job_directories(
                    self._settings, job_id, remove_inputs=True, remove_work=True
                )
                self._persist_terminal_failure(
                    job_id,
                    from_states=(JobStatus.VALIDATING,),
                    error_code=step_err.error_code,
                    error_message=step_err.error_message,
                )
                return

            if self._stop_event.is_set():
                return

            # Tx 2: Commit validating -> processing
            entered_processing = False
            with session_scope(self._session_factory) as session:
                fresh_job = session.get(MediaJob, job_id)
                if fresh_job is None or fresh_job.status != JobStatus.VALIDATING.value:
                    return
                if fresh_job.cancel_requested:
                    cleanup_job_directories(
                        self._settings, job_id, remove_inputs=True, remove_work=True
                    )
                    self._mark_cancelled(session, job_id, from_states=(JobStatus.VALIDATING,))
                    return
                try:
                    transition_job_status(
                        session,
                        job_id,
                        (JobStatus.VALIDATING,),
                        JobStatus.PROCESSING,
                        now=utc_now(),
                        require_not_cancelled=True,
                        input_format=validated_format_name,
                        duration_seconds=validated_duration,
                        progress_percent=0,
                    )
                    entered_processing = True
                except InvalidJobTransitionError:
                    pass

            if not entered_processing:
                if self._is_job_cancel_requested(job_id):
                    cleanup_job_directories(
                        self._settings, job_id, remove_inputs=True, remove_work=True
                    )
                    self._persist_cancelled(job_id, from_states=(JobStatus.VALIDATING,))
                return

            def _emit_progress(pct: int) -> None:
                try:
                    with session_scope(self._session_factory) as p_session:
                        update_job_progress(p_session, job_id, pct)
                except SQLAlchemyError:
                    pass

            try:
                if canonical_output_format == "MP4":
                    assert validated_video is not None
                    completed_output = execute_mp4_conversion_job(
                        job_id=job_id,
                        input_file=staged_file,
                        validated=validated_video,
                        quality_preset=quality_preset,
                        settings=self._settings,
                        stop_event=self._stop_event,
                        should_cancel=lambda: self._is_job_cancel_requested(job_id),
                        on_progress=_emit_progress,
                    )
                else:
                    assert validated_audio is not None
                    completed_output = execute_mp3_conversion_job(
                        job_id=job_id,
                        input_file=staged_file,
                        validated=validated_audio,
                        quality_preset=quality_preset,
                        settings=self._settings,
                        stop_event=self._stop_event,
                        should_cancel=lambda: self._is_job_cancel_requested(job_id),
                        on_progress=_emit_progress,
                    )
            except ConversionInterruptedError:
                return
            except ConversionCancelledError:
                cleanup_job_directories(
                    self._settings,
                    job_id,
                    remove_inputs=True,
                    remove_work=True,
                    remove_outputs=True,
                )
                self._persist_cancelled(job_id, from_states=(JobStatus.PROCESSING,))
                return
            except ConversionStepError as step_err:
                cleanup_job_directories(
                    self._settings,
                    job_id,
                    remove_inputs=True,
                    remove_work=True,
                    remove_outputs=True,
                )
                self._persist_terminal_failure(
                    job_id,
                    from_states=(JobStatus.PROCESSING,),
                    error_code=step_err.error_code,
                    error_message=step_err.error_message,
                )
                return

            # M1 Finalization Order:
            # Promote output occurred inside conversion execution. Next strictly remove
            # and verify BOTH input and work directories before committing `completed`,
            # so no polling client ever sees `completed` with leftovers.
            try:
                strict_cleanup_job_directories(
                    self._settings,
                    job_id,
                    remove_inputs=True,
                    remove_work=True,
                )
            except StorageCleanupError as cleanup_err:
                logger.error(
                    "job_worker_storage_cleanup_failed",
                    extra={"job_id": job_id, "error_type": type(cleanup_err).__name__},
                )
                cleanup_job_directories(self._settings, job_id, remove_outputs=True)
                self._persist_terminal_failure(
                    job_id,
                    from_states=(JobStatus.PROCESSING,),
                    error_code="STORAGE_CLEANUP_FAILED",
                    error_message="Temporary staging cleanup could not be verified after conversion.",
                )
                return

            if self._is_job_cancel_requested(job_id):
                cleanup_job_directories(
                    self._settings,
                    job_id,
                    remove_inputs=True,
                    remove_work=True,
                    remove_outputs=True,
                )
                self._persist_cancelled(job_id, from_states=(JobStatus.PROCESSING,))
                return

            # Tx 3: Finalize processing -> completed only if not cancelled concurrently
            completed_committed = False
            with session_scope(self._session_factory) as session:
                now = utc_now()
                completion_updates: dict[str, object] = {
                    "output_path": completed_output.relative_output_path,
                    "output_size_bytes": completed_output.output_size_bytes,
                    "progress_percent": 100,
                    "completed_at": now,
                }
                if completed_output.verified_duration_seconds is not None:
                    completion_updates["duration_seconds"] = (
                        completed_output.verified_duration_seconds
                    )
                try:
                    transition_job_status(
                        session,
                        job_id,
                        (JobStatus.PROCESSING,),
                        JobStatus.COMPLETED,
                        now=now,
                        require_not_cancelled=True,
                        **completion_updates,
                    )
                    completed_committed = True
                except InvalidJobTransitionError:
                    pass

            if not completed_committed:
                # Concurrent cancellation won before completion commit: discard output safely.
                cleanup_job_directories(
                    self._settings,
                    job_id,
                    remove_inputs=True,
                    remove_work=True,
                    remove_outputs=True,
                )
                if self._is_job_cancel_requested(job_id):
                    self._persist_cancelled(job_id, from_states=(JobStatus.PROCESSING,))
        except Exception as exc:
            logger.error(
                "job_worker_processing_error",
                extra={"job_id": job_id, "error_type": type(exc).__name__},
            )
            cleanup_job_directories(self._settings, job_id, remove_work=True)
            self._recover_failed_worker_job(job_id)

    @staticmethod
    def _mark_cancelled(
        session: Session,
        job_id: str,
        *,
        from_states: tuple[JobStatus, ...] = (JobStatus.VALIDATING, JobStatus.PROCESSING),
    ) -> None:
        now = utc_now()
        try:
            transition_job_status(
                session,
                job_id,
                from_states,
                JobStatus.CANCELLED,
                now=now,
                error_code="CANCELLED_BY_USER",
                error_message="Job cancelled by user request.",
                completed_at=now,
            )
        except InvalidJobTransitionError:
            pass

    @staticmethod
    def _mark_failed(
        session: Session,
        job_id: str,
        *,
        error_code: str,
        error_message: str,
        from_states: tuple[JobStatus, ...] = (JobStatus.VALIDATING,),
    ) -> None:
        now = utc_now()
        transition_job_status(
            session,
            job_id,
            from_states,
            JobStatus.FAILED,
            now=now,
            require_not_cancelled=True,
            error_code=error_code,
            error_message=error_message,
            completed_at=now,
        )
