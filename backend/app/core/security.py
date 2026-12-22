import hashlib
import re
import secrets
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, Response, status

from app.core.config import Settings, get_settings

CLIENT_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,64}$")


def generate_client_token() -> str:
    """Generate a high-entropy URL-safe client ownership token."""
    return secrets.token_urlsafe(32)


def is_valid_client_token(raw_token: str | None) -> bool:
    return bool(raw_token and CLIENT_TOKEN_PATTERN.fullmatch(raw_token))


def hash_client_token(raw_token: str) -> str:
    """Compute the SHA-256 hex digest persisted in SQLite (never store raw tokens)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def resolve_existing_owner_hash(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> str | None:
    """Extract and validate the client ownership cookie, returning its SHA-256 hash or None."""
    raw_token = request.cookies.get(settings.client_cookie_name)
    if not is_valid_client_token(raw_token):
        return None
    assert raw_token is not None
    return hash_client_token(raw_token)


def get_or_issue_client_token(
    request: Request,
    settings: Settings,
) -> tuple[str, str | None]:
    """Return (owner_token_hash, new_raw_token_if_issued)."""
    existing_token = request.cookies.get(settings.client_cookie_name)
    if is_valid_client_token(existing_token):
        assert existing_token is not None
        return hash_client_token(existing_token), None

    new_token = generate_client_token()
    return hash_client_token(new_token), new_token


def set_client_ownership_cookie(
    response: Response,
    raw_token: str,
    request: Request,
    settings: Settings,
) -> None:
    """Attach the HttpOnly SameSite=Lax ownership cookie without logging raw tokens."""
    if settings.cookie_secure is not None:
        is_secure = settings.cookie_secure
    else:
        is_secure = request.url.scheme == "https" or settings.environment.lower() == "production"

    response.set_cookie(
        key=settings.client_cookie_name,
        value=raw_token,
        max_age=settings.client_cookie_max_age_seconds,
        path="/",
        httponly=True,
        samesite="lax",
        secure=is_secure,
    )


def _normalize_origin(raw_url: str) -> str | None:
    cleaned = (raw_url or "").strip()
    if not cleaned or cleaned.lower() == "null":
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if scheme not in {"http", "https"} or not netloc:
        return None
    return f"{scheme}://{netloc}"


def verify_csrf_origin(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """
    Protect cookie-authenticated state-changing endpoints against CSRF.

    Validates Origin / Referer against configured trusted origins and rejects
    cross-site fetches or missing origin headers on cookie-bearing POST requests.
    """
    trusted_origins = {
        normalized
        for origin in settings.cors_origins
        if (normalized := _normalize_origin(origin)) is not None
    }
    request_origin = _normalize_origin(f"{request.url.scheme}://{request.url.netloc}")
    if request_origin:
        trusted_origins.add(request_origin)

    raw_origin = request.headers.get("origin")
    if raw_origin is not None:
        normalized_origin = _normalize_origin(raw_origin)
        if not normalized_origin or normalized_origin not in trusted_origins:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Untrusted request origin.",
            )
        return

    raw_referer = request.headers.get("referer")
    if raw_referer is not None:
        normalized_referer = _normalize_origin(raw_referer)
        if not normalized_referer or normalized_referer not in trusted_origins:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Untrusted request referer.",
            )
        return

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-site request blocked.",
        )

    if settings.client_cookie_name in request.cookies:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Origin header is required for cookie-authenticated requests.",
        )
