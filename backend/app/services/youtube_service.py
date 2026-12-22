from dataclasses import dataclass
import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx

from app.core.config import Settings
from app.schemas.youtube import YouTubeInspectResponse

ALLOWED_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
    }
)
ALLOWED_AUTHOR_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
    }
)
ALLOWED_THUMBNAIL_HOSTS = frozenset(
    {
        "i.ytimg.com",
        "i1.ytimg.com",
        "i2.ytimg.com",
        "i3.ytimg.com",
        "i4.ytimg.com",
        "s.ytimg.com",
        "img.youtube.com",
        "yt3.ggpht.com",
    }
)

VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_OEMBED_URL = "https://www.youtube.com/oembed"


class YouTubeURLValidationError(ValueError):
    """Raised when a submitted URL fails YouTube URL allowlist or ID validation."""


@dataclass(frozen=True)
class ParsedYouTubeTarget:
    video_id: str
    original_url: str
    watch_url: str
    embed_url: str


def sanitize_oembed_https_url(
    raw_value: object,
    allowed_hosts: frozenset[str],
) -> str | None:
    """Validate optional oEmbed URLs against HTTPS and an exact official host allowlist."""
    if not isinstance(raw_value, str):
        return None

    cleaned = raw_value.strip()
    if not cleaned or len(cleaned) > 2048 or any(ch.isspace() for ch in cleaned):
        return None

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None

    if parsed.scheme.lower() != "https":
        return None

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None

    if parsed.port is not None and parsed.port != 443:
        return None

    netloc_host = parsed.netloc.split(":", 1)[0].lower()
    hostname = (parsed.hostname or "").lower()
    if not hostname or netloc_host != hostname or hostname not in allowed_hosts:
        return None

    return cleaned


def parse_youtube_url(raw_url: str) -> ParsedYouTubeTarget:
    """Validate and extract a YouTube video ID strictly from allowlisted YouTube URL shapes."""
    cleaned = (raw_url or "").strip()
    if not cleaned or len(cleaned) > 2048:
        raise YouTubeURLValidationError("Please provide a valid YouTube URL.")

    if any(ch.isspace() for ch in cleaned):
        raise YouTubeURLValidationError("YouTube URL must not contain whitespace.")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise YouTubeURLValidationError("YouTube URL must use http:// or https://.")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise YouTubeURLValidationError("URL credentials are not allowed.")

    if parsed.port is not None:
        expected_port = 443 if scheme == "https" else 80
        if parsed.port != expected_port:
            raise YouTubeURLValidationError("Unexpected port in YouTube URL.")

    if parsed.fragment:
        raise YouTubeURLValidationError("URL fragments (#...) are not supported in YouTube URLs.")

    netloc_host = parsed.netloc.split(":", 1)[0].lower()
    hostname = (parsed.hostname or "").lower()
    if not hostname or netloc_host != hostname or hostname not in ALLOWED_YOUTUBE_HOSTS:
        raise YouTubeURLValidationError(
            "Unsupported hostname. Only youtube.com, www.youtube.com, m.youtube.com, and youtu.be are supported."
        )

    raw_path = parsed.path or ""
    if "//" in raw_path:
        raise YouTubeURLValidationError("Malformed path in YouTube URL.")

    segments = [segment for segment in raw_path.split("/") if segment]
    video_id: str | None = None

    if hostname == "youtu.be":
        if len(segments) != 1:
            raise YouTubeURLValidationError(
                "Shortened youtu.be URLs must follow https://youtu.be/<video_id>."
            )
        video_id = segments[0]
    elif segments == ["watch"]:
        raw_v_tokens = [
            part[2:]
            for part in parsed.query.split("&")
            if part.startswith("v=")
        ]
        if any("%" in token for token in raw_v_tokens):
            raise YouTubeURLValidationError(
                "Percent-encoded YouTube video IDs are not allowed."
            )

        query_params = parse_qs(parsed.query, keep_blank_values=True)
        v_values = query_params.get("v", [])
        if len(v_values) != 1:
            raise YouTubeURLValidationError(
                "YouTube watch URLs must include a single 'v' video ID parameter."
            )
        video_id = v_values[0]
    elif len(segments) == 2 and segments[0] in {"shorts", "embed", "live"}:
        video_id = segments[1]
    else:
        raise YouTubeURLValidationError(
            "Unsupported YouTube URL format. Use watch?v=, youtu.be/, /shorts/, /embed/, or /live/."
        )

    if not video_id or not VIDEO_ID_PATTERN.fullmatch(video_id):
        raise YouTubeURLValidationError(
            "Invalid YouTube video ID. Expected an 11-character alphanumeric, '-' or '_' identifier."
        )

    return ParsedYouTubeTarget(
        video_id=video_id,
        original_url=cleaned,
        watch_url=f"https://www.youtube.com/watch?v={video_id}",
        embed_url=f"https://www.youtube.com/embed/{video_id}",
    )


async def fetch_youtube_oembed(
    target: ParsedYouTubeTarget,
    settings: Settings,
    client: httpx.AsyncClient,
) -> YouTubeInspectResponse:
    """Fetch official YouTube oEmbed metadata using only the validated canonical watch URL."""
    base_kwargs = {
        "video_id": target.video_id,
        "original_url": target.original_url,
        "watch_url": target.watch_url,
        "embed_url": target.embed_url,
    }

    try:
        async with client.stream(
            "GET",
            YOUTUBE_OEMBED_URL,
            params={"url": target.watch_url, "format": "json"},
            headers={"Accept": "application/json"},
        ) as response:
            if response.status_code in {401, 403}:
                return YouTubeInspectResponse(
                    **base_kwargs,
                    metadata_status="restricted",
                    status_message=(
                        "Public oEmbed metadata is restricted or disabled by the video owner."
                    ),
                )

            if response.status_code in {400, 404}:
                return YouTubeInspectResponse(
                    **base_kwargs,
                    metadata_status="unavailable",
                    status_message=(
                        "This video is private, deleted, or unavailable via YouTube oEmbed."
                    ),
                )

            if 300 <= response.status_code < 400:
                return YouTubeInspectResponse(
                    **base_kwargs,
                    metadata_status="error",
                    status_message=(
                        f"YouTube oEmbed returned an unexpected redirect (HTTP {response.status_code})."
                    ),
                )

            if response.status_code != 200:
                return YouTubeInspectResponse(
                    **base_kwargs,
                    metadata_status="error",
                    status_message=(
                        f"YouTube oEmbed returned unexpected HTTP {response.status_code}."
                    ),
                )

            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > settings.youtube_oembed_max_bytes:
                    return YouTubeInspectResponse(
                        **base_kwargs,
                        metadata_status="error",
                        status_message="YouTube oEmbed response exceeded maximum allowed size.",
                    )
                chunks.append(chunk)

        payload = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Unexpected oEmbed response shape.")

        raw_title = payload.get("title")
        raw_author = payload.get("author_name")

        return YouTubeInspectResponse(
            **base_kwargs,
            title=raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None,
            author_name=(
                raw_author.strip() if isinstance(raw_author, str) and raw_author.strip() else None
            ),
            author_url=sanitize_oembed_https_url(
                payload.get("author_url"), ALLOWED_AUTHOR_HOSTS
            ),
            thumbnail_url=sanitize_oembed_https_url(
                payload.get("thumbnail_url"), ALLOWED_THUMBNAIL_HOSTS
            ),
            metadata_status="available",
            status_message=(
                "Official metadata retrieved via YouTube oEmbed. "
                "Metadata inspection does not provide a downloadable video file."
            ),
        )
    except httpx.TimeoutException:
        return YouTubeInspectResponse(
            **base_kwargs,
            metadata_status="timeout",
            status_message="YouTube oEmbed request timed out before metadata could be retrieved.",
        )
    except (httpx.HTTPError, UnicodeDecodeError, ValueError):
        return YouTubeInspectResponse(
            **base_kwargs,
            metadata_status="error",
            status_message="Unable to parse official metadata from YouTube oEmbed.",
        )
