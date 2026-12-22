export const TERMINAL_JOB_STATUSES = new Set([
  "completed",
  "failed",
  "cancelled",
  "expired",
]);

export const NON_RETRYABLE_POLL_STATUSES = new Set([400, 401, 403, 404, 410, 422]);

export function isTerminalJobStatus(status) {
  return TERMINAL_JOB_STATUSES.has(status);
}

/**
 * Guard active job state updates against wrong-job payloads, older timestamps,
 * or late non-terminal poll responses trying to overwrite a terminal state.
 */
export function mergeActiveJobState(prevJob, nextJob, expectedJobId = null) {
  if (!nextJob || typeof nextJob !== "object") {
    return prevJob;
  }
  if (expectedJobId && nextJob.id !== expectedJobId) {
    return prevJob;
  }
  if (prevJob && prevJob.id !== nextJob.id && expectedJobId && prevJob.id === expectedJobId) {
    return prevJob;
  }
  if (
    prevJob &&
    prevJob.id === nextJob.id &&
    isTerminalJobStatus(prevJob.status) &&
    !isTerminalJobStatus(nextJob.status)
  ) {
    return prevJob;
  }
  if (prevJob && prevJob.id === nextJob.id && prevJob.updated_at && nextJob.updated_at) {
    const prevMs = Date.parse(prevJob.updated_at);
    const nextMs = Date.parse(nextJob.updated_at);
    if (Number.isFinite(prevMs) && Number.isFinite(nextMs) && nextMs < prevMs) {
      return prevJob;
    }
  }
  return nextJob;
}

function waitWithAbort(delayMs, signal) {
  return new Promise((resolve) => {
    if (signal?.aborted) {
      resolve();
      return;
    }

    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, delayMs);

    function onAbort() {
      clearTimeout(timer);
      resolve();
    }

    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export async function pollJobUntilTerminal({
  jobId,
  fetchStatus,
  onUpdate,
  onError,
  onTransientError,
  onRecovered,
  signal,
  intervalMs = 600,
  baseErrorDelayMs = 1000,
  maxErrorDelayMs = 10000,
  maxAttempts = null,
}) {
  let attempts = 0;
  let consecutiveErrors = 0;

  while (!signal?.aborted && (maxAttempts === null || attempts < maxAttempts)) {
    attempts += 1;
    let job;

    try {
      job = await fetchStatus(jobId, { signal });
    } catch (err) {
      if (err && err.name === "AbortError") {
        return null;
      }
      if (err && typeof err.status === "number" && NON_RETRYABLE_POLL_STATUSES.has(err.status)) {
        onError?.(err);
        return null;
      }
      consecutiveErrors += 1;
      const retryDelayMs = Math.min(
        maxErrorDelayMs,
        baseErrorDelayMs * Math.pow(2, consecutiveErrors - 1)
      );
      if (onTransientError) {
        onTransientError({
          error: err,
          consecutiveErrors,
          retryDelayMs,
        });
      } else {
        onError?.(err);
      }
      await waitWithAbort(retryDelayMs, signal);
      continue;
    }

    if (signal?.aborted) {
      return null;
    }

    if (consecutiveErrors > 0) {
      consecutiveErrors = 0;
      onRecovered?.();
    }

    if (!job || (job.id && job.id !== jobId)) {
      await waitWithAbort(intervalMs, signal);
      continue;
    }

    onUpdate?.(job);

    if (isTerminalJobStatus(job?.status)) {
      return job;
    }

    await waitWithAbort(intervalMs, signal);
  }

  return null;
}
