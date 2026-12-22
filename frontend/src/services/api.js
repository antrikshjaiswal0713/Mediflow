const ENV_API_BASE_URL =
  typeof import.meta !== "undefined" && import.meta.env
    ? import.meta.env.VITE_API_BASE_URL
    : undefined;

const API_BASE_URL = (ENV_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");

async function requestJson(path, options = {}) {
  const { signal, ...fetchOptions } = options;
  let response;

  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      credentials: "include",
      ...fetchOptions,
      signal,
    });
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw err;
    }
    throw new Error(
      "Unable to connect to Mediflow backend. Verify the FastAPI server is running."
    );
  }

  const rawText = await response.text();
  let parsed = null;

  if (rawText) {
    try {
      parsed = JSON.parse(rawText);
    } catch {
      if (response.ok) {
        throw new Error("Received an invalid JSON response from Mediflow backend.");
      }
    }
  }

  if (!response.ok) {
    const detail =
      (parsed && typeof parsed.detail === "string" && parsed.detail) ||
      (parsed && typeof parsed.message === "string" && parsed.message) ||
      `Request failed with HTTP ${response.status}.`;
    const err = new Error(detail);
    err.status = response.status;
    throw err;
  }

  if (parsed === null || typeof parsed !== "object") {
    throw new Error("Received an empty or invalid JSON response from Mediflow backend.");
  }

  return parsed;
}

export async function getBackendHealth({ signal } = {}) {
  return requestJson("/api/health", { signal });
}

export async function inspectYouTubeUrl(url, { signal } = {}) {
  return requestJson("/api/youtube/inspect", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ url }),
    signal,
  });
}

export async function probeLocalMedia(file, { signal } = {}) {
  const formData = new FormData();
  formData.append("file", file);

  return requestJson("/api/media/probe", {
    method: "POST",
    body: formData,
    signal,
  });
}

export async function createConversionJob(
  file,
  { outputFormat, qualityPreset, authorizationConfirmed },
  { signal } = {}
) {
  const formData = new FormData();
  formData.append("file", file);
  formData.append("output_format", outputFormat);
  formData.append("quality_preset", qualityPreset);
  formData.append("authorization_confirmed", authorizationConfirmed ? "true" : "false");

  return requestJson("/api/jobs", {
    method: "POST",
    body: formData,
    signal,
  });
}

export async function getJobStatus(jobId, { signal } = {}) {
  return requestJson(`/api/jobs/${encodeURIComponent(jobId)}`, { signal });
}

export async function listJobs({ limit = 20, offset = 0, status } = {}, { signal } = {}) {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  if (status) {
    params.set("status", status);
  }
  return requestJson(`/api/jobs?${params.toString()}`, { signal });
}

export async function cancelJob(jobId, { signal } = {}) {
  return requestJson(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
    signal,
  });
}

export function getJobDownloadUrl(jobId) {
  return `${API_BASE_URL}/api/jobs/${encodeURIComponent(jobId)}/download`;
}

export async function downloadJobOutput(jobId, fallbackFilename = "mediflow_converted.mp4", { signal } = {}) {
  let response;
  try {
    response = await fetch(getJobDownloadUrl(jobId), {
      credentials: "include",
      signal,
    });
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw err;
    }
    throw new Error("Unable to download converted output from Mediflow backend.");
  }

  if (!response.ok) {
    let detail = `Download failed with HTTP ${response.status}.`;
    try {
      const rawText = await response.text();
      if (rawText) {
        const parsed = JSON.parse(rawText);
        if (parsed && typeof parsed.detail === "string" && parsed.detail) {
          detail = parsed.detail;
        }
      }
    } catch {
      // Keep status-based fallback message when body is empty or non-JSON
    }
    const err = new Error(detail);
    err.status = response.status;
    throw err;
  }

  const blob = await response.blob();
  return {
    blob,
    filename: fallbackFilename || "mediflow_converted.mp4",
  };
}
