from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.health import router as health_router
from app.api.jobs import router as jobs_router
from app.api.media import router as media_router
from app.api.youtube import router as youtube_router
from app.core.body_limit import UploadBodyLimitMiddleware
from app.core.config import get_settings
from app.db.database import init_database, session_scope
from app.services.job_service import recover_interrupted_jobs
from app.services.media_probe_service import cleanup_stale_staging_dirs
from app.workers.job_worker import JobWorker


@asynccontextmanager
async def lifespan(application: FastAPI):
    settings_provider = application.dependency_overrides.get(get_settings, get_settings)
    settings = settings_provider()

    settings.temp_staging_dir.mkdir(parents=True, exist_ok=True)
    cleanup_stale_staging_dirs(settings)

    engine, session_factory = init_database(settings)
    application.state.db_engine = engine
    application.state.db_session_factory = session_factory
    application.state.db_url = settings.effective_database_url

    with session_scope(session_factory) as session:
        recovered_queued_ids = recover_interrupted_jobs(session, settings=settings)

    worker = JobWorker(session_factory=session_factory, settings=settings)
    application.state.job_worker = worker
    worker.start(initial_job_ids=recovered_queued_ids)

    try:
        yield
    finally:
        await worker.stop()
        engine.dispose()
        application.state.job_worker = None
        application.state.db_engine = None
        application.state.db_session_factory = None


def create_app() -> FastAPI:
    settings = get_settings()

    application = FastAPI(
        title=settings.app_name,
        description=settings.app_description,
        version=settings.app_version,
        lifespan=lifespan,
    )

    # UploadBodyLimitMiddleware is added before CORSMiddleware; because Starlette inserts
    # middlewares at index 0, CORSMiddleware becomes outermost and attaches CORS headers
    # even on 413 responses emitted by UploadBodyLimitMiddleware.
    application.add_middleware(UploadBodyLimitMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    application.include_router(health_router)
    application.include_router(youtube_router)
    application.include_router(media_router)
    application.include_router(jobs_router)

    @application.get("/")
    async def root():
        return {
            "message": "Welcome to Mediflow API",
            "status": "running",
        }

    return application


app = create_app()
