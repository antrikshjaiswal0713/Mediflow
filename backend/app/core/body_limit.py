from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings, get_settings

UPLOAD_LIMITED_PATHS = frozenset({"/api/media/probe", "/api/jobs"})


class _RequestBodyTooLarge(HTTPException):
    def __init__(self, detail: str) -> None:
        super().__init__(status_code=413, detail=detail)


def _resolve_settings(scope: Scope) -> Settings:
    app_ref = scope.get("app")
    if app_ref is not None and hasattr(app_ref, "dependency_overrides"):
        provider = app_ref.dependency_overrides.get(get_settings, get_settings)
        return provider()
    return get_settings()


class UploadBodyLimitMiddleware:
    """Enforce maximum HTTP body size on upload endpoints before multipart parsing."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        normalized_path = scope.get("path", "").rstrip("/") or "/"
        if method != "POST" or normalized_path not in UPLOAD_LIMITED_PATHS:
            await self.app(scope, receive, send)
            return

        settings = _resolve_settings(scope)
        max_body_bytes = settings.max_probe_request_body_bytes
        limit_detail = (
            f"Request body exceeds maximum allowed size "
            f"({settings.max_upload_size_mb} MB upload limit plus multipart overhead)."
        )

        cl_values = Headers(scope=scope).getlist("content-length")
        if cl_values:
            parsed_lengths: set[int] = set()
            for raw_value in cl_values:
                try:
                    val = int(raw_value.strip())
                except ValueError:
                    response = JSONResponse(
                        {"detail": "Invalid Content-Length header."}, status_code=400
                    )
                    await response(scope, receive, send)
                    return
                if val < 0:
                    response = JSONResponse(
                        {"detail": "Invalid Content-Length header."}, status_code=400
                    )
                    await response(scope, receive, send)
                    return
                parsed_lengths.add(val)

            if len(parsed_lengths) > 1:
                response = JSONResponse(
                    {"detail": "Conflicting Content-Length headers."}, status_code=400
                )
                await response(scope, receive, send)
                return

            content_length = next(iter(parsed_lengths))
            if content_length > max_body_bytes:
                response = JSONResponse({"detail": limit_detail}, status_code=413)
                await response(scope, receive, send)
                return

        received_bytes = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message.get("type") == "http.request":
                body_chunk = message.get("body", b"")
                received_bytes += len(body_chunk)
                if received_bytes > max_body_bytes:
                    raise _RequestBodyTooLarge(limit_detail)
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _RequestBodyTooLarge as exc:
            if response_started:
                raise
            response = JSONResponse({"detail": exc.detail}, status_code=413)
            await response(scope, receive, send)
