import sys
from pathlib import Path

import pytest

# Ensure `backend/` is importable regardless of working directory when pytest runs.
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.limits import InMemoryRateLimiter
from app.main import app


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def reset_app_limiters():
    """Ensure per-process rate limiters and semaphores do not leak state between tests."""
    app.state._rate_limiter = InMemoryRateLimiter()
    app.state._ffprobe_semaphores = {}
    app.state._youtube_semaphores = {}
    yield
    app.dependency_overrides.clear()
