from contextlib import contextmanager
import threading
from typing import Iterator

from fastapi import Depends, Request
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import Settings, get_settings


class Base(DeclarativeBase):
    pass


_factory_init_lock = threading.Lock()


def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
    finally:
        cursor.close()


def create_sqlite_engine(settings: Settings) -> Engine:
    """Create a SQLite SQLAlchemy engine configured for WAL mode and safe concurrency."""
    db_url = settings.effective_database_url
    if db_url.startswith("sqlite:///"):
        db_file = settings.database_path
        db_file.parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(
        db_url,
        connect_args={"check_same_thread": False, "timeout": 5.0},
        pool_pre_ping=True,
    )
    event.listen(engine, "connect", _configure_sqlite_connection)
    return engine


def init_database(settings: Settings) -> tuple[Engine, sessionmaker[Session]]:
    """Initialize storage directories, SQLite engine, and tables idempotently."""
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    settings.inputs_dir.mkdir(parents=True, exist_ok=True)
    settings.work_dir.mkdir(parents=True, exist_ok=True)
    settings.outputs_dir.mkdir(parents=True, exist_ok=True)
    settings.temp_staging_dir.mkdir(parents=True, exist_ok=True)

    # Import models before metadata.create_all so all tables/indexes are registered.
    from app.models.job import MediaJob  # noqa: F401

    engine = create_sqlite_engine(settings)
    Base.metadata.create_all(bind=engine, checkfirst=True)
    session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    return engine, session_factory


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide an explicit transactional scope around synchronous DB work."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session_factory(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> sessionmaker[Session]:
    """Retrieve or lazily initialize the app's SQLite sessionmaker."""
    expected_url = settings.effective_database_url
    current_url = getattr(request.app.state, "db_url", None)
    session_factory = getattr(request.app.state, "db_session_factory", None)

    if session_factory is None or current_url != expected_url:
        with _factory_init_lock:
            current_url = getattr(request.app.state, "db_url", None)
            session_factory = getattr(request.app.state, "db_session_factory", None)
            if session_factory is None or current_url != expected_url:
                old_engine = getattr(request.app.state, "db_engine", None)
                if old_engine is not None:
                    old_engine.dispose()
                engine, session_factory = init_database(settings)
                request.app.state.db_engine = engine
                request.app.state.db_session_factory = session_factory
                request.app.state.db_url = expected_url

    return session_factory


def get_db_session(
    session_factory: sessionmaker[Session] = Depends(get_session_factory),
) -> Iterator[Session]:
    """FastAPI dependency yielding an explicit transactional SQLAlchemy session."""
    with session_scope(session_factory) as session:
        yield session
