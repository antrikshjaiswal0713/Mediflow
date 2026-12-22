export const ALLOWED_YOUTUBE_HOSTS = new Set([
  "youtube.com",
  "www.youtube.com",
  "m.youtube.com",
  "youtu.be",
]);

export const ALLOWED_AUTHOR_HOSTS = new Set([
  "youtube.com",
  "www.youtube.com",
  "m.youtube.com",
]);

export const ALLOWED_THUMBNAIL_HOSTS = new Set([
  "i.ytimg.com",
  "i1.ytimg.com",
  "i2.ytimg.com",
  "i3.ytimg.com",
  "i4.ytimg.com",
  "s.ytimg.com",
  "img.youtube.com",
  "yt3.ggpht.com",
]);

const VIDEO_ID_REGEX = /^[A-Za-z0-9_-]{11}$/;

export function sanitizeSafeHttpsUrl(rawUrl, allowedHosts) {
  if (typeof rawUrl !== "string") {
    return null;
  }
  const cleaned = rawUrl.trim();
  if (!cleaned || /\s/.test(cleaned)) {
    return null;
  }
  try {
    const parsed = new URL(cleaned);
    if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.port) {
      return null;
    }
    const host = parsed.hostname.toLowerCase();
    if (!allowedHosts.has(host)) {
      return null;
    }
    return parsed.toString();
  } catch {
    return null;
  }
}

export function validateYouTubeUrlInput(rawUrl) {
  const cleaned = String(rawUrl || "").trim();
  if (!cleaned) {
    return { valid: false, videoId: null, error: "Enter a YouTube URL to inspect." };
  }
  if (/\s/.test(cleaned)) {
    return { valid: false, videoId: null, error: "YouTube URL must not contain spaces." };
  }

  let parsed;
  try {
    parsed = new URL(cleaned);
  } catch {
    return {
      valid: false,
      videoId: null,
      error: "Enter a valid URL starting with https:// or http://.",
    };
  }

  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return { valid: false, videoId: null, error: "Only http:// and https:// URLs are supported." };
  }

  const authorityMatch = cleaned.match(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/([^/?#]*)/);
  const hasRawAt = Boolean(authorityMatch && authorityMatch[1].includes("@"));
  if (parsed.username || parsed.password || hasRawAt) {
    return { valid: false, videoId: null, error: "URL credentials are not allowed." };
  }

  if (parsed.port) {
    const expectedPort = parsed.protocol === "https:" ? "443" : "80";
    if (parsed.port !== expectedPort) {
      return { valid: false, videoId: null, error: "Unexpected port in YouTube URL." };
    }
  }

  if (parsed.hash) {
    return {
      valid: false,
      videoId: null,
      error: "URL fragments (#...) are not supported in YouTube URLs.",
    };
  }

  const host = parsed.hostname.toLowerCase();
  if (!ALLOWED_YOUTUBE_HOSTS.has(host)) {
    return {
      valid: false,
      videoId: null,
      error:
        "Unsupported host. Use youtube.com/watch?v=, youtu.be/, /shorts/, /embed/, or /live/.",
    };
  }

  if (parsed.pathname.includes("//")) {
    return { valid: false, videoId: null, error: "Malformed YouTube URL path." };
  }

  const segments = parsed.pathname.split("/").filter(Boolean);
  let videoId = null;

  if (host === "youtu.be") {
    if (segments.length !== 1) {
      return {
        valid: false,
        videoId: null,
        error: "Shortened links must follow https://youtu.be/<video_id>.",
      };
    }
    videoId = segments[0];
  } else if (segments.length === 1 && segments[0] === "watch") {
    const rawQuery = cleaned.split("?", 2)[1] || "";
    const hasEncodedV = rawQuery
      .split("&")
      .some((part) => part.startsWith("v=") && part.slice(2).includes("%"));
    if (hasEncodedV) {
      return {
        valid: false,
        videoId: null,
        error: "Percent-encoded YouTube video IDs are not allowed.",
      };
    }

    const vValues = parsed.searchParams.getAll("v");
    if (vValues.length !== 1) {
      return {
        valid: false,
        videoId: null,
        error: "Watch URLs must include a single 'v' video ID parameter.",
      };
    }
    videoId = vValues[0];
  } else if (
    segments.length === 2 &&
    (segments[0] === "shorts" || segments[0] === "embed" || segments[0] === "live")
  ) {
    videoId = segments[1];
  } else {
    return {
      valid: false,
      videoId: null,
      error:
        "Unsupported YouTube URL format. Use watch?v=, youtu.be/, /shorts/, /embed/, or /live/.",
    };
  }

  if (!videoId || !VIDEO_ID_REGEX.test(videoId)) {
    return {
      valid: false,
      videoId: null,
      error: "Invalid YouTube video ID. Expected an 11-character video identifier.",
    };
  }

  return { valid: true, videoId, error: "" };
}
