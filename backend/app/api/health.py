from fastapi import APIRouter, Depends

from app.core.config import Settings, get_settings, get_tooling_readiness

router = APIRouter(tags=["health"])


@router.get("/api/health")
async def health_check(settings: Settings = Depends(get_settings)):
    """Return service health and tool readiness without exposing internal paths."""
    tooling = get_tooling_readiness(settings)
    mp4_ready = bool(tooling["mp4_conversion"])
    mp3_ready = bool(tooling["mp3_conversion"])

    return {
        "status": "healthy",
        "service": settings.app_service_name,
        "version": settings.app_version,
        "environment": settings.environment,
        "capabilities": {
            "youtube_oembed": True,
            "ffmpeg": bool(tooling["ffmpeg"]),
            "ffprobe": bool(tooling["ffprobe"]),
            "max_upload_mb": settings.max_upload_size_mb,
            "max_output_mb": settings.max_output_size_mb,
            "max_duration_seconds": settings.max_media_duration_seconds,
            "max_resolution": f"{settings.max_video_width}x{settings.max_video_height}",
            "conversion_formats": {
                "video": ["MP4"] if mp4_ready else [],
                # MP3 appears only when implementation + libmp3lame + mp3 muxer + ffprobe are ready.
                "audio": ["MP3"] if mp3_ready else [],
            },
            "audio_capabilities": tooling["audio_encoders"],
        },
    }
