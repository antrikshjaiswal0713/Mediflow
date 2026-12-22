import assert from "node:assert/strict";
import test from "node:test";

import {
  cancelJob,
  createConversionJob,
  downloadJobOutput,
  getBackendHealth,
  getJobStatus,
  inspectYouTubeUrl,
  listJobs,
} from "../src/services/api.js";
import {
  isTerminalJobStatus,
  mergeActiveJobState,
  NON_RETRYABLE_POLL_STATUSES,
  pollJobUntilTerminal,
} from "../src/utils/jobPolling.js";
import {
  ALLOWED_AUTHOR_HOSTS,
  ALLOWED_THUMBNAIL_HOSTS,
  sanitizeSafeHttpsUrl,
  validateYouTubeUrlInput,
} from "../src/utils/mediaValidation.js";
import { createSingleFlightGuard } from "../src/utils/singleFlight.js";

test("validateYouTubeUrlInput accepts valid formats and rejects credentials/fragments/encoded IDs", () => {
  assert.deepEqual(
    validateYouTubeUrlInput("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    { valid: true, videoId: "dQw4w9WgXcQ", error: "" }
  );
  assert.deepEqual(
    validateYouTubeUrlInput("https://youtu.be/dQw4w9WgXcQ?si=abc"),
    { valid: true, videoId: "dQw4w9WgXcQ", error: "" }
  );

  for (const bad of [
    "https://@www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://user:pass@www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ#fragment",
    "https://www.youtube.com/watch?v=%64Qw4w9WgXcQ",
    "https://www.youtube.com/shorts/%64Qw4w9WgXcQ",
    "https://evil.example.com/watch?v=dQw4w9WgXcQ",
  ]) {
    const result = validateYouTubeUrlInput(bad);
    assert.equal(result.valid, false, `Expected rejection for ${bad}`);
  }
});

test("sanitizeSafeHttpsUrl rejects javascript, data, file, http, and unapproved domains", () => {
  assert.equal(
    sanitizeSafeHttpsUrl("https://www.youtube.com/@creator", ALLOWED_AUTHOR_HOSTS),
    "https://www.youtube.com/@creator"
  );
  assert.equal(
    sanitizeSafeHttpsUrl("https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg", ALLOWED_THUMBNAIL_HOSTS),
    "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"
  );

  for (const unsafe of [
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "file:///etc/passwd",
    "http://www.youtube.com/@creator",
    "http://127.0.0.1:8000/img.jpg",
    "https://evil.example.com/phish",
    "https://user:pass@i.ytimg.com/img.jpg",
  ]) {
    assert.equal(sanitizeSafeHttpsUrl(unsafe, ALLOWED_AUTHOR_HOSTS), null);
    assert.equal(sanitizeSafeHttpsUrl(unsafe, ALLOWED_THUMBNAIL_HOSTS), null);
  }
});

test("createSingleFlightGuard prevents duplicate submissions and supports cancellation", () => {
  const guard = createSingleFlightGuard();
  const first = guard.start();
  assert.ok(first);
  assert.equal(guard.isActive(), true);

  const duplicate = guard.start();
  assert.equal(duplicate, null);
  assert.equal(first.signal.aborted, false);

  guard.cancel();
  assert.equal(first.signal.aborted, true);
  assert.equal(first.isCurrent(), false);
  assert.equal(guard.isActive(), false);

  const retry = guard.start();
  assert.ok(retry);
  assert.equal(retry.isCurrent(), true);
  retry.finish();
  assert.equal(guard.isActive(), false);
});

test("api client passes AbortSignal, credentials, and handles errors cleanly", async () => {
  const originalFetch = globalThis.fetch;

  try {
    globalThis.fetch = async (_url, options) => {
      assert.equal(options.credentials, "include");
      assert.ok(options.signal instanceof AbortSignal);
      return new Response(JSON.stringify({ status: "healthy" }), { status: 200 });
    };
    const controller = new AbortController();
    const health = await getBackendHealth({ signal: controller.signal });
    assert.equal(health.status, "healthy");

    // Job submission sends FormData with credentials: "include"
    globalThis.fetch = async (url, options) => {
      assert.match(url, /\/api\/jobs$/);
      assert.equal(options.method, "POST");
      assert.equal(options.credentials, "include");
      assert.ok(options.body instanceof FormData);
      assert.equal(options.body.get("output_format"), "MP4");
      assert.equal(options.body.get("quality_preset"), "High");
      assert.equal(options.body.get("authorization_confirmed"), "true");
      return new Response(JSON.stringify({ id: "job-1", status: "queued" }), { status: 202 });
    };
    const fakeFile = new Blob(["\x00\x00\x00\x20ftypisom"], { type: "video/mp4" });
    const created = await createConversionJob(fakeFile, {
      outputFormat: "MP4",
      qualityPreset: "High",
      authorizationConfirmed: true,
    });
    assert.equal(created.status, "queued");

    // Job listing, status, and cancel helpers
    globalThis.fetch = async (url, options) => {
      assert.equal(options.credentials, "include");
      if (url.includes("/cancel")) {
        assert.equal(options.method, "POST");
        return new Response(JSON.stringify({ id: "job-1", status: "cancelled" }), { status: 200 });
      }
      if (url.includes("/api/jobs/job-1")) {
        return new Response(
          JSON.stringify({
            id: "job-1",
            status: "failed",
            error_code: "CONVERSION_NOT_IMPLEMENTED",
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ summary: { total: 1 }, items: [{ id: "job-1" }] }), {
        status: 200,
      });
    };
    const listed = await listJobs({ limit: 10, offset: 0 });
    assert.equal(listed.summary.total, 1);
    const statusRes = await getJobStatus("job-1");
    assert.equal(statusRes.error_code, "CONVERSION_NOT_IMPLEMENTED");
    const cancelled = await cancelJob("job-1");
    assert.equal(cancelled.status, "cancelled");

    // AbortError propagates directly without wrapping as connectivity error
    globalThis.fetch = async (_url, options) => {
      assert.equal(options.signal.aborted, true);
      const err = new Error("Aborted");
      err.name = "AbortError";
      throw err;
    };
    const aborted = new AbortController();
    aborted.abort();
    await assert.rejects(
      () => inspectYouTubeUrl("https://www.youtube.com/watch?v=dQw4w9WgXcQ", { signal: aborted.signal }),
      (err) => err.name === "AbortError"
    );

    // HTTP 409 error propagates server detail and attaches HTTP status
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: "Cannot cancel job in terminal state 'failed'." }), {
        status: 409,
      });
    await assert.rejects(
      () => cancelJob("job-1"),
      (err) => err.status === 409 && /terminal state/.test(err.message)
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("pollJobUntilTerminal stops on terminal CONVERSION_NOT_IMPLEMENTED and cleans up on abort", async () => {
  assert.equal(isTerminalJobStatus("queued"), false);
  assert.equal(isTerminalJobStatus("validating"), false);
  assert.equal(isTerminalJobStatus("failed"), true);
  assert.equal(isTerminalJobStatus("cancelled"), true);

  // Stops on terminal failed state
  const states = [
    { id: "j1", status: "queued" },
    { id: "j1", status: "validating" },
    {
      id: "j1",
      status: "failed",
      error_code: "CONVERSION_NOT_IMPLEMENTED",
      error_message: "Media conversion is not implemented yet.",
    },
  ];
  let idx = 0;
  const observed = [];
  const finalJob = await pollJobUntilTerminal({
    jobId: "j1",
    intervalMs: 5,
    fetchStatus: async () => states[idx++],
    onUpdate: (job) => observed.push(job),
  });
  assert.equal(finalJob.status, "failed");
  assert.equal(finalJob.error_code, "CONVERSION_NOT_IMPLEMENTED");
  assert.equal(observed.length, 3);

  // Stops cleanly on AbortController abort without firing onError
  const controller = new AbortController();
  let errorCalled = false;
  let polls = 0;
  const pollPromise = pollJobUntilTerminal({
    jobId: "j2",
    intervalMs: 500,
    signal: controller.signal,
    fetchStatus: async () => {
      polls += 1;
      return { id: "j2", status: "queued" };
    },
    onError: () => {
      errorCalled = true;
    },
  });
  setTimeout(() => controller.abort(), 20);
  const abortedResult = await pollPromise;
  assert.equal(abortedResult, null);
  assert.equal(errorCalled, false);
  assert.equal(polls, 1);
});

test("pollJobUntilTerminal continues past 40 attempts (>24s equivalent) until terminal", async () => {
  let count = 0;
  const result = await pollJobUntilTerminal({
    jobId: "long-job",
    intervalMs: 1,
    fetchStatus: async () => {
      count += 1;
      if (count < 55) {
        return { id: "long-job", status: count === 1 ? "queued" : "validating" };
      }
      return {
        id: "long-job",
        status: "failed",
        error_code: "CONVERSION_NOT_IMPLEMENTED",
      };
    },
  });

  assert.equal(count, 55);
  assert.equal(result.status, "failed");
  assert.equal(result.error_code, "CONVERSION_NOT_IMPLEMENTED");
});

test("pollJobUntilTerminal uses bounded exponential backoff on transient errors and recovers", async () => {
  let callIndex = 0;
  const transientNotices = [];
  let recoveredCount = 0;

  const finalJob = await pollJobUntilTerminal({
    jobId: "flaky-job",
    intervalMs: 2,
    baseErrorDelayMs: 4,
    maxErrorDelayMs: 10,
    fetchStatus: async () => {
      callIndex += 1;
      if (callIndex <= 4) {
        throw new Error("Temporary connection loss");
      }
      if (callIndex === 5) {
        return { id: "flaky-job", status: "validating" };
      }
      return {
        id: "flaky-job",
        status: "failed",
        error_code: "CONVERSION_NOT_IMPLEMENTED",
      };
    },
    onTransientError: (info) => transientNotices.push(info),
    onRecovered: () => {
      recoveredCount += 1;
    },
  });

  assert.equal(finalJob.status, "failed");
  assert.equal(transientNotices.length, 4);
  assert.deepEqual(
    transientNotices.map((n) => n.retryDelayMs),
    [4, 8, 10, 10]
  );
  assert.equal(recoveredCount, 1);
});

test("pollJobUntilTerminal aborts cleanly during transient-error backoff wait", async () => {
  const controller = new AbortController();
  let calls = 0;

  const promise = pollJobUntilTerminal({
    jobId: "abort-backoff",
    intervalMs: 5,
    baseErrorDelayMs: 500,
    maxErrorDelayMs: 1000,
    signal: controller.signal,
    fetchStatus: async () => {
      calls += 1;
      throw new Error("Offline");
    },
  });

  setTimeout(() => controller.abort(), 20);
  const res = await promise;
  assert.equal(res, null);
  assert.equal(calls, 1);
});

test("mergeActiveJobState prevents wrong-job, post-cancel, and out-of-order updates", () => {
  const cancelledJob = {
    id: "job-1",
    status: "cancelled",
    updated_at: "2026-12-22T12:00:05.000Z",
    error_code: "CANCELLED_BY_USER",
  };

  // Late non-terminal poll for same job must not overwrite terminal cancelled response
  const staleNonTerminal = {
    id: "job-1",
    status: "validating",
    updated_at: "2026-12-22T12:00:06.000Z",
  };
  assert.deepEqual(
    mergeActiveJobState(cancelledJob, staleNonTerminal, "job-1"),
    cancelledJob
  );

  // Wrong job payload from overlapping request is rejected when expectedJobId="job-2"
  const oldJobPayload = {
    id: "job-1",
    status: "failed",
    updated_at: "2026-12-22T12:00:09.000Z",
  };
  const job2 = {
    id: "job-2",
    status: "queued",
    updated_at: "2026-12-22T12:00:08.000Z",
  };
  assert.deepEqual(
    mergeActiveJobState(job2, oldJobPayload, "job-2"),
    job2
  );

  // Older updated_at timestamp cannot overwrite newer state
  const newerJob2 = {
    id: "job-2",
    status: "validating",
    updated_at: "2026-12-22T12:00:10.000Z",
  };
  const olderJob2 = {
    id: "job-2",
    status: "queued",
    updated_at: "2026-12-22T12:00:08.000Z",
  };
  assert.deepEqual(
    mergeActiveJobState(newerJob2, olderJob2, "job-2"),
    newerJob2
  );

  // Valid forward update succeeds
  const terminalJob2 = {
    id: "job-2",
    status: "failed",
    updated_at: "2026-12-22T12:00:12.000Z",
    error_code: "CONVERSION_NOT_IMPLEMENTED",
  };
  assert.deepEqual(
    mergeActiveJobState(newerJob2, terminalJob2, "job-2"),
    terminalJob2
  );
});

test("pollJobUntilTerminal stops immediately on permanent 400/401/403/404 status without retry", async () => {
  assert.equal(NON_RETRYABLE_POLL_STATUSES.has(404), true);
  assert.equal(NON_RETRYABLE_POLL_STATUSES.has(403), true);
  assert.equal(NON_RETRYABLE_POLL_STATUSES.has(503), false);

  let fetchCalls = 0;
  let transientCalled = 0;
  let fatalError = null;

  const res = await pollJobUntilTerminal({
    jobId: "missing-job",
    intervalMs: 5,
    baseErrorDelayMs: 5,
    maxErrorDelayMs: 10,
    fetchStatus: async () => {
      fetchCalls += 1;
      const err = new Error("Job not found.");
      err.status = 404;
      throw err;
    },
    onTransientError: () => {
      transientCalled += 1;
    },
    onError: (err) => {
      fatalError = err;
    },
  });

  assert.equal(res, null);
  assert.equal(fetchCalls, 1);
  assert.equal(transientCalled, 0);
  assert.equal(fatalError?.status, 404);
});

test("pollJobUntilTerminal reports progress updates and stops cleanly on completed download", async () => {
  const sequence = [
    { id: "j-mp4", status: "queued", progress_percent: 0, download_url: null },
    { id: "j-mp4", status: "validating", progress_percent: 0, download_url: null },
    { id: "j-mp4", status: "processing", progress_percent: 45, download_url: null },
    {
      id: "j-mp4",
      status: "completed",
      progress_percent: 100,
      download_url: "/api/jobs/j-mp4/download",
    },
  ];
  let idx = 0;
  const seen = [];

  const finalJob = await pollJobUntilTerminal({
    jobId: "j-mp4",
    intervalMs: 2,
    fetchStatus: async () => sequence[idx++],
    onUpdate: (job) => seen.push({ status: job.status, progress: job.progress_percent }),
  });

  assert.equal(finalJob.status, "completed");
  assert.equal(finalJob.progress_percent, 100);
  assert.equal(finalJob.download_url, "/api/jobs/j-mp4/download");
  assert.deepEqual(seen, [
    { status: "queued", progress: 0 },
    { status: "validating", progress: 0 },
    { status: "processing", progress: 45 },
    { status: "completed", progress: 100 },
  ]);
});

test("downloadJobOutput sends credentials and surfaces error status on expired/failed downloads", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async (url, options) => {
      assert.match(url, /\/api\/jobs\/j-mp4\/download$/);
      assert.equal(options.credentials, "include");
      return new Response(new Uint8Array([0, 0, 0, 32, 102, 116, 121, 112]), {
        status: 200,
        headers: { "Content-Type": "video/mp4" },
      });
    };
    const dl = await downloadJobOutput("j-mp4", "demo_converted.mp4");
    assert.equal(dl.filename, "demo_converted.mp4");
    assert.equal(dl.blob.size, 8);

    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: "Converted output has expired." }), {
        status: 410,
      });
    await assert.rejects(
      () => downloadJobOutput("j-mp4"),
      (err) => err.status === 410 && /expired/.test(err.message)
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});
