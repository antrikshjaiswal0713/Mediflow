import { useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Download,
  ExternalLink,
  FileAudio,
  FileVideo,
  Globe,
  Info,
  Link2,
  Loader2,
  Music2,
  Play,
  RefreshCw,
  Search,
  ShieldCheck,
  UploadCloud,
  Video,
  X,
} from "lucide-react";
import {
  cancelJob,
  createConversionJob,
  downloadJobOutput,
  getJobStatus,
  inspectYouTubeUrl,
  probeLocalMedia,
} from "../../services/api";
import {
  ALLOWED_AUTHOR_HOSTS,
  ALLOWED_THUMBNAIL_HOSTS,
  ALLOWED_YOUTUBE_HOSTS,
  sanitizeSafeHttpsUrl,
  validateYouTubeUrlInput,
} from "../../utils/mediaValidation";
import {
  isTerminalJobStatus,
  mergeActiveJobState,
  pollJobUntilTerminal,
} from "../../utils/jobPolling";
import { createSingleFlightGuard } from "../../utils/singleFlight";

const SUPPORTED_VIDEO_EXTENSIONS = [".mp4", ".webm", ".mov", ".mkv"];
const SUPPORTED_AUDIO_EXTENSIONS = [".mp3", ".wav", ".aac", ".m4a", ".flac", ".ogg"];
const AUDIO_EXTENSION_SET = new Set(SUPPORTED_AUDIO_EXTENSIONS);
const SUPPORTED_FILE_EXTENSIONS = new Set([
  ...SUPPORTED_VIDEO_EXTENSIONS,
  ...SUPPORTED_AUDIO_EXTENSIONS,
]);
const FILE_INPUT_ACCEPT = [...SUPPORTED_VIDEO_EXTENSIONS, ...SUPPORTED_AUDIO_EXTENSIONS].join(",");

const VIDEO_OUTPUT_FORMATS = [
  { value: "MP4", label: "MP4", meta: "H.264 / AAC", disabled: false },
  { value: "WebM", label: "WebM", meta: "VP9 / Opus (Coming Later)", disabled: true },
];

const AUDIO_OUTPUT_FORMATS = [
  { value: "MP3", label: "MP3", meta: "Coming Later", disabled: true },
  { value: "WAV", label: "WAV", meta: "Coming Later", disabled: true },
  { value: "AAC", label: "AAC", meta: "Coming Later", disabled: true },
];

const JOB_PHASE_LABELS = {
  queued: "Queued for FFprobe validation",
  validating: "Validating media with FFprobe",
  processing: "Converting to MP4 (H.264 / AAC)",
  completed: "MP4 conversion complete",
  failed: "Conversion failed",
  cancelled: "Cancelled",
  expired: "Output expired",
};

const QUALITY_OPTIONS = [
  { value: "High", label: "High", meta: "Best fidelity" },
  { value: "Medium", label: "Medium", meta: "Balanced size" },
  { value: "Low", label: "Low", meta: "Compact file" },
];

function getFileExtension(filename) {
  const index = filename.lastIndexOf(".");
  if (index <= 0) {
    return "";
  }
  return filename.slice(index).toLowerCase();
}

function formatFileSize(bytes) {
  if (typeof bytes !== "number" || Number.isNaN(bytes) || bytes < 0) {
    return "—";
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatDuration(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) {
    return "—";
  }
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  if (mins === 0) {
    return `${secs.toFixed(1)}s`;
  }
  return `${mins}m ${secs.toFixed(1)}s`;
}

export default function MediaWorkspace({
  mode = "video",
  onModeChange,
  maxUploadMb = 200,
  onJobsUpdated,
}) {
  const [inputMode, setInputMode] = useState("youtube");

  // YouTube workflow state
  const [youtubeUrl, setYoutubeUrl] = useState("");
  const [youtubeValidationError, setYoutubeValidationError] = useState("");
  const [youtubeLoading, setYoutubeLoading] = useState(false);
  const [youtubeError, setYoutubeError] = useState("");
  const [youtubeResult, setYoutubeResult] = useState(null);
  const youtubeInputRef = useRef(null);
  const youtubeGuardRef = useRef(null);

  // Local file inspection & job submission state
  const [selectedFile, setSelectedFile] = useState(null);
  const [isDragActive, setIsDragActive] = useState(false);
  const [fileValidationError, setFileValidationError] = useState("");
  const [probeLoading, setProbeLoading] = useState(false);
  const [probeError, setProbeError] = useState("");
  const [probeResult, setProbeResult] = useState(null);
  const fileInputRef = useRef(null);
  const probeGuardRef = useRef(null);

  // M6.3 conversion job state
  const [authorizationConfirmed, setAuthorizationConfirmed] = useState(false);
  const [jobSubmitting, setJobSubmitting] = useState(false);
  const [jobError, setJobError] = useState("");
  const [jobConnectionWarning, setJobConnectionWarning] = useState("");
  const [activeJob, setActiveJob] = useState(null);
  const [cancellingJob, setCancellingJob] = useState(false);
  const [downloadingJob, setDownloadingJob] = useState(false);
  const jobSubmitGuardRef = useRef(null);
  const jobPollAbortRef = useRef(null);
  const jobCancelAbortRef = useRef(null);
  const activePollJobIdRef = useRef(null);
  const pollGenerationRef = useRef(0);

  // Target output preset state
  const [format, setFormat] = useState(mode === "audio" ? "MP3" : "MP4");
  const [quality, setQuality] = useState("High");

  function getYouTubeGuard() {
    if (youtubeGuardRef.current === null) {
      youtubeGuardRef.current = createSingleFlightGuard();
    }
    return youtubeGuardRef.current;
  }

  function getProbeGuard() {
    if (probeGuardRef.current === null) {
      probeGuardRef.current = createSingleFlightGuard();
    }
    return probeGuardRef.current;
  }

  function getJobSubmitGuard() {
    if (jobSubmitGuardRef.current === null) {
      jobSubmitGuardRef.current = createSingleFlightGuard();
    }
    return jobSubmitGuardRef.current;
  }

  useEffect(() => {
    return () => {
      youtubeGuardRef.current?.cancel();
      probeGuardRef.current?.cancel();
      jobSubmitGuardRef.current?.cancel();
      pollGenerationRef.current += 1;
      activePollJobIdRef.current = null;
      jobPollAbortRef.current?.abort();
      jobPollAbortRef.current = null;
      jobCancelAbortRef.current?.abort();
      jobCancelAbortRef.current = null;
    };
  }, []);

  const selectedFileExt = selectedFile ? getFileExtension(selectedFile.name) : "";
  const isSelectedAudioOnly = Boolean(selectedFileExt && AUDIO_EXTENSION_SET.has(selectedFileExt));
  const effectiveTargetMode = isSelectedAudioOnly ? "audio" : mode;
  const availableFormats =
    effectiveTargetMode === "audio" ? AUDIO_OUTPUT_FORMATS : VIDEO_OUTPUT_FORMATS;
  const enabledFormats = availableFormats.filter((item) => !item.disabled);
  const selectedFormat = enabledFormats.some((item) => item.value === format)
    ? format
    : enabledFormats[0]?.value || availableFormats[0].value;
  const isMp4TargetSupported = effectiveTargetMode === "video" && selectedFormat === "MP4";

  const maxUploadBytes = maxUploadMb * 1024 * 1024;
  const youtubePreview = youtubeUrl.trim() ? validateYouTubeUrlInput(youtubeUrl) : null;

  const safeWatchUrl = youtubeResult
    ? sanitizeSafeHttpsUrl(youtubeResult.watch_url, ALLOWED_YOUTUBE_HOSTS)
    : null;
  const safeAuthorUrl = youtubeResult
    ? sanitizeSafeHttpsUrl(youtubeResult.author_url, ALLOWED_AUTHOR_HOSTS)
    : null;
  const safeThumbnailUrl = youtubeResult
    ? sanitizeSafeHttpsUrl(youtubeResult.thumbnail_url, ALLOWED_THUMBNAIL_HOSTS)
    : null;

  function switchInputMode(nextInputMode) {
    if (nextInputMode === inputMode) {
      return;
    }
    getYouTubeGuard().cancel();
    setYoutubeLoading(false);

    getProbeGuard().cancel();
    setProbeLoading(false);

    getJobSubmitGuard().cancel();
    setJobSubmitting(false);

    setInputMode(nextInputMode);
  }

  function switchTargetMode(nextMode) {
    if (isSelectedAudioOnly && nextMode === "video") {
      return;
    }
    if (nextMode === mode) {
      return;
    }
    onModeChange?.(nextMode);
    setFormat(nextMode === "audio" ? "MP3" : "MP4");
  }

  function handleTargetTabKeyDown(event) {
    if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
      event.preventDefault();
      if (!isSelectedAudioOnly) {
        switchTargetMode(mode === "video" ? "audio" : "video");
      }
    }
  }

  function handleYouTubeUrlChange(event) {
    setYoutubeUrl(event.target.value);
    if (youtubeValidationError) {
      setYoutubeValidationError("");
    }
    if (youtubeError) {
      setYoutubeError("");
    }
    if (youtubeResult) {
      setYoutubeResult(null);
    }
  }

  function cancelYouTubeInspection() {
    getYouTubeGuard().cancel();
    setYoutubeLoading(false);
  }

  function handleClearYouTube() {
    cancelYouTubeInspection();
    setYoutubeUrl("");
    setYoutubeValidationError("");
    setYoutubeError("");
    setYoutubeResult(null);
    youtubeInputRef.current?.focus();
  }

  async function runYouTubeInspection() {
    if (youtubeLoading) {
      return;
    }

    const check = validateYouTubeUrlInput(youtubeUrl);
    if (!check.valid) {
      setYoutubeValidationError(check.error);
      setYoutubeError("");
      setYoutubeResult(null);
      youtubeInputRef.current?.focus();
      return;
    }

    const flight = getYouTubeGuard().start();
    if (!flight) {
      return;
    }

    setYoutubeValidationError("");
    setYoutubeError("");
    setYoutubeLoading(true);

    try {
      const result = await inspectYouTubeUrl(youtubeUrl.trim(), {
        signal: flight.signal,
      });
      if (flight.isCurrent()) {
        setYoutubeResult(result);
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      if (flight.isCurrent()) {
        setYoutubeResult(null);
        setYoutubeError(
          err instanceof Error ? err.message : "Unable to inspect YouTube URL."
        );
      }
    } finally {
      if (flight.isCurrent()) {
        setYoutubeLoading(false);
      }
      flight.finish();
    }
  }

  function handleYouTubeSubmit(event) {
    event.preventDefault();
    runYouTubeInspection();
  }

  function acceptCandidateFile(file) {
    if (probeLoading || jobSubmitting) {
      return;
    }
    setProbeResult(null);
    setProbeError("");
    setJobError("");

    if (!file) {
      setSelectedFile(null);
      setFileValidationError("");
      return;
    }

    const ext = getFileExtension(file.name);
    if (!ext || !SUPPORTED_FILE_EXTENSIONS.has(ext)) {
      setSelectedFile(null);
      setFileValidationError(
        `Unsupported file type '${ext || "unknown"}'. Supported: MP4, WebM, MOV, MKV, MP3, WAV, AAC, M4A, FLAC, OGG.`
      );
      return;
    }

    if (file.size === 0) {
      setSelectedFile(null);
      setFileValidationError("The selected file is empty (0 bytes).");
      return;
    }

    if (file.size > maxUploadBytes) {
      setSelectedFile(null);
      setFileValidationError(
        `File exceeds the ${maxUploadMb} MB upload limit.`
      );
      return;
    }

    setFileValidationError("");
    setSelectedFile(file);

    if (AUDIO_EXTENSION_SET.has(ext) && mode !== "audio") {
      onModeChange?.("audio");
      setFormat("MP3");
    }
  }

  function handleFileInputChange(event) {
    const file = event.target.files?.[0] ?? null;
    acceptCandidateFile(file);
  }

  function handleDrop(event) {
    event.preventDefault();
    setIsDragActive(false);
    if (probeLoading || jobSubmitting) {
      return;
    }
    const file = event.dataTransfer?.files?.[0] ?? null;
    acceptCandidateFile(file);
  }

  function stopActiveJobPolling() {
    pollGenerationRef.current += 1;
    activePollJobIdRef.current = null;
    jobPollAbortRef.current?.abort();
    jobPollAbortRef.current = null;
    jobCancelAbortRef.current?.abort();
    jobCancelAbortRef.current = null;
  }

  function cancelLocalProbe() {
    getProbeGuard().cancel();
    setProbeLoading(false);
  }

  function handleClearFile() {
    cancelLocalProbe();
    getJobSubmitGuard().cancel();
    stopActiveJobPolling();
    setJobSubmitting(false);
    setSelectedFile(null);
    setFileValidationError("");
    setProbeError("");
    setProbeResult(null);
    setJobError("");
    setJobConnectionWarning("");
    setActiveJob(null);
    setCancellingJob(false);
    setDownloadingJob(false);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  }

  async function runLocalProbe() {
    if (probeLoading || jobSubmitting) {
      return;
    }

    if (!selectedFile) {
      setFileValidationError("Select or drop a supported video or audio file first.");
      return;
    }

    const flight = getProbeGuard().start();
    if (!flight) {
      return;
    }

    setFileValidationError("");
    setProbeError("");
    setProbeLoading(true);

    try {
      const result = await probeLocalMedia(selectedFile, {
        signal: flight.signal,
      });
      if (flight.isCurrent()) {
        setProbeResult(result);
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      if (flight.isCurrent()) {
        setProbeResult(null);
        setProbeError(
          err instanceof Error ? err.message : "Unable to inspect uploaded media file."
        );
      }
    } finally {
      if (flight.isCurrent()) {
        setProbeLoading(false);
      }
      flight.finish();
    }
  }

  function startJobPolling(jobId) {
    stopActiveJobPolling();
    const generation = ++pollGenerationRef.current;
    activePollJobIdRef.current = jobId;
    const controller = new AbortController();
    jobPollAbortRef.current = controller;

    pollJobUntilTerminal({
      jobId,
      fetchStatus: getJobStatus,
      signal: controller.signal,
      intervalMs: 600,
      baseErrorDelayMs: 1000,
      maxErrorDelayMs: 10000,
      onUpdate: (updatedJob) => {
        if (generation !== pollGenerationRef.current || activePollJobIdRef.current !== jobId) {
          return;
        }
        setJobConnectionWarning("");
        setActiveJob((prev) => mergeActiveJobState(prev, updatedJob, jobId));
        if (isTerminalJobStatus(updatedJob?.status)) {
          onJobsUpdated?.();
        }
      },
      onTransientError: ({ consecutiveErrors, retryDelayMs }) => {
        if (generation !== pollGenerationRef.current || activePollJobIdRef.current !== jobId) {
          return;
        }
        const retrySeconds = Math.max(1, Math.round(retryDelayMs / 1000));
        setJobConnectionWarning(
          `Backend temporarily unreachable while checking job status (attempt #${consecutiveErrors}, retrying in ${retrySeconds}s). Your job remains active on the server.`
        );
      },
      onRecovered: () => {
        if (generation !== pollGenerationRef.current || activePollJobIdRef.current !== jobId) {
          return;
        }
        setJobConnectionWarning("");
      },
      onError: (err) => {
        if (generation !== pollGenerationRef.current || activePollJobIdRef.current !== jobId) {
          return;
        }
        setJobConnectionWarning("");
        setJobError(err instanceof Error ? err.message : "Unable to refresh job status.");
      },
    }).finally(() => {
      if (jobPollAbortRef.current === controller) {
        jobPollAbortRef.current = null;
      }
    });
  }

  async function handleSubmitJob() {
    if (jobSubmitting || probeLoading) {
      return;
    }
    if (!selectedFile) {
      setFileValidationError("Select or drop a supported video or audio file first.");
      return;
    }
    if (!authorizationConfirmed) {
      setJobError(
        "Confirm that you own or have explicit authorization to process this media before submitting a job."
      );
      return;
    }

    if (!isMp4TargetSupported) {
      setJobError("Only local video conversion to MP4 is enabled in Milestone 6.3.");
      return;
    }

    // Abort any prior active polling loop immediately when a new submission starts.
    stopActiveJobPolling();

    const flight = getJobSubmitGuard().start();
    if (!flight) {
      return;
    }

    setFileValidationError("");
    setJobError("");
    setJobConnectionWarning("");
    setJobSubmitting(true);

    try {
      const created = await createConversionJob(
        selectedFile,
        {
          outputFormat: selectedFormat,
          qualityPreset: quality,
          authorizationConfirmed: true,
        },
        { signal: flight.signal }
      );
      if (flight.isCurrent()) {
        activePollJobIdRef.current = created.id;
        setActiveJob(created);
        onJobsUpdated?.();
        if (!isTerminalJobStatus(created.status)) {
          startJobPolling(created.id);
        }
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      if (flight.isCurrent()) {
        setJobError(err instanceof Error ? err.message : "Unable to submit media job.");
      }
    } finally {
      if (flight.isCurrent()) {
        setJobSubmitting(false);
      }
      flight.finish();
    }
  }

  async function handleCancelActiveJob() {
    if (!activeJob || cancellingJob || isTerminalJobStatus(activeJob.status)) {
      return;
    }
    const targetJobId = activeJob.id;
    const cancelGeneration = pollGenerationRef.current;
    jobCancelAbortRef.current?.abort();
    const cancelController = new AbortController();
    jobCancelAbortRef.current = cancelController;

    setCancellingJob(true);
    setJobError("");

    try {
      const updated = await cancelJob(targetJobId, { signal: cancelController.signal });
      if (
        pollGenerationRef.current !== cancelGeneration ||
        (activePollJobIdRef.current && activePollJobIdRef.current !== targetJobId)
      ) {
        return;
      }
      setActiveJob((prev) => mergeActiveJobState(prev, updated, targetJobId));
      if (isTerminalJobStatus(updated.status)) {
        stopActiveJobPolling();
      }
      onJobsUpdated?.();
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      if (pollGenerationRef.current === cancelGeneration) {
        setJobError(err instanceof Error ? err.message : "Unable to cancel job.");
      }
    } finally {
      if (jobCancelAbortRef.current === cancelController) {
        jobCancelAbortRef.current = null;
      }
      setCancellingJob(false);
    }
  }

  async function handleDownloadActiveJob() {
    if (!activeJob || activeJob.status !== "completed" || !activeJob.download_url || downloadingJob) {
      return;
    }
    setDownloadingJob(true);
    setJobError("");
    try {
      const { blob, filename } = await downloadJobOutput(
        activeJob.id,
        activeJob.output_filename || "mediflow_converted.mp4"
      );
      const objectUrl = URL.createObjectURL(blob);
      try {
        const anchor = document.createElement("a");
        anchor.href = objectUrl;
        anchor.download = filename;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
      } finally {
        URL.revokeObjectURL(objectUrl);
      }
    } catch (err) {
      setJobError(err instanceof Error ? err.message : "Unable to download MP4 output.");
    } finally {
      setDownloadingJob(false);
    }
  }

  return (
    <section className="workspace-card" aria-labelledby="workspace-heading">
      <div className="workspace-header">
        <div className="workspace-title-group">
          <h2 id="workspace-heading" className="workspace-title">
            Media Workspace
          </h2>
          <p className="workspace-description">
            Inspect YouTube metadata, probe local media via FFprobe, or convert local video files to MP4.
          </p>
        </div>

        <div
          className="mode-tabs"
          role="tablist"
          aria-label="Target output category"
          onKeyDown={handleTargetTabKeyDown}
        >
          <button
            id="tab-video"
            type="button"
            role="tab"
            aria-selected={effectiveTargetMode === "video"}
            disabled={isSelectedAudioOnly}
            className={`mode-tab ${effectiveTargetMode === "video" ? "active" : ""}`}
            onClick={() => switchTargetMode("video")}
          >
            <Video size={16} className="mode-tab-icon" aria-hidden="true" />
            <span>Video</span>
          </button>

          <button
            id="tab-audio"
            type="button"
            role="tab"
            aria-selected={effectiveTargetMode === "audio"}
            className={`mode-tab ${effectiveTargetMode === "audio" ? "active" : ""}`}
            onClick={() => switchTargetMode("audio")}
          >
            <Music2 size={16} className="mode-tab-icon" aria-hidden="true" />
            <span>Audio</span>
          </button>
        </div>
      </div>

      <div className="workspace-form">
        {/* Three clearly separated input modes */}
        <div className="input-mode-section">
          <div className="input-mode-header">
            <span className="selector-legend">Input Source Mode</span>
          </div>

          <div
            className="input-mode-grid"
            role="tablist"
            aria-label="Media input source modes"
          >
            <button
              id="source-tab-youtube"
              type="button"
              role="tab"
              aria-selected={inputMode === "youtube"}
              aria-controls="source-panel-youtube"
              className={`input-mode-card ${inputMode === "youtube" ? "active" : ""}`}
              onClick={() => switchInputMode("youtube")}
            >
              <span className="input-mode-top">
                <span className="input-mode-title">
                  <Link2 size={16} aria-hidden="true" />
                  <span>YouTube URL</span>
                </span>
                <span className="badge-available">Metadata Only</span>
              </span>
              <span className="input-mode-desc">
                Validate YouTube links and preview official public metadata.
              </span>
            </button>

            <button
              id="source-tab-local"
              type="button"
              role="tab"
              aria-selected={inputMode === "local"}
              aria-controls="source-panel-local"
              className={`input-mode-card ${inputMode === "local" ? "active" : ""}`}
              onClick={() => switchInputMode("local")}
            >
              <span className="input-mode-top">
                <span className="input-mode-title">
                  <UploadCloud size={16} aria-hidden="true" />
                  <span>Local File</span>
                </span>
                <span className="badge-available">Probe &amp; Jobs</span>
              </span>
              <span className="input-mode-desc">
                Upload local video or audio up to {maxUploadMb} MB to inspect or queue a job.
              </span>
            </button>

            <button
              id="source-tab-direct-url"
              type="button"
              role="tab"
              aria-selected={false}
              aria-disabled="true"
              disabled
              className="input-mode-card disabled-mode"
            >
              <span className="input-mode-top">
                <span className="input-mode-title">
                  <Globe size={16} aria-hidden="true" />
                  <span>Direct Media URL</span>
                </span>
                <span className="badge-upcoming">Coming Later</span>
              </span>
              <span className="input-mode-desc">
                Authorized external media links with SSRF guards arrive in a later milestone.
              </span>
            </button>
          </div>
        </div>

        {/* Mode 1: YouTube URL Inspection */}
        {inputMode === "youtube" && (
          <form
            id="source-panel-youtube"
            role="tabpanel"
            aria-labelledby="source-tab-youtube"
            className="source-panel active-url"
            onSubmit={handleYouTubeSubmit}
            noValidate
          >
            <div className="source-panel-header">
              <label htmlFor="youtube-url-input" className="source-panel-label">
                <Link2 size={16} aria-hidden="true" />
                <span>YouTube Video URL</span>
              </label>
              {youtubePreview?.valid && (
                <span className="badge-available">ID: {youtubePreview.videoId}</span>
              )}
            </div>

            <div className="url-input-row">
              <div className="url-input-wrapper">
                <Link2 size={16} className="url-input-icon" aria-hidden="true" />
                <input
                  ref={youtubeInputRef}
                  id="youtube-url-input"
                  name="youtubeUrl"
                  type="url"
                  className={`url-input ${youtubeValidationError ? "has-error" : ""}`}
                  placeholder="https://www.youtube.com/watch?v=dQw4w9WgXcQ"
                  value={youtubeUrl}
                  onChange={handleYouTubeUrlChange}
                  disabled={youtubeLoading}
                  aria-invalid={Boolean(youtubeValidationError)}
                  aria-describedby="youtube-url-hint"
                />
              </div>

              {youtubeLoading ? (
                <button
                  type="button"
                  className="btn btn-secondary"
                  onClick={cancelYouTubeInspection}
                >
                  <X size={16} aria-hidden="true" />
                  <span>Cancel</span>
                </button>
              ) : (
                <button
                  type="button"
                  className="btn btn-secondary"
                  onClick={handleClearYouTube}
                  disabled={!youtubeUrl && !youtubeValidationError && !youtubeResult && !youtubeError}
                >
                  <X size={16} aria-hidden="true" />
                  <span>Clear</span>
                </button>
              )}

              <button
                type="submit"
                className="btn btn-primary"
                disabled={youtubeLoading}
              >
                {youtubeLoading ? (
                  <Loader2 size={16} className="spin-icon" aria-hidden="true" />
                ) : (
                  <Search size={16} aria-hidden="true" />
                )}
                <span>{youtubeLoading ? "Inspecting..." : "Inspect"}</span>
              </button>
            </div>

            {youtubeValidationError && (
              <p className="field-error" role="alert">
                <AlertCircle size={15} aria-hidden="true" />
                <span>{youtubeValidationError}</span>
              </p>
            )}

            <p id="youtube-url-hint" className="field-hint">
              Supports youtube.com/watch?v=, youtu.be/, /shorts/, /embed/, and /live/. Inspects
              official public metadata only.
            </p>

            {youtubeError && (
              <div className="inline-alert error" role="alert">
                <div className="inline-alert-content">
                  <AlertCircle size={18} aria-hidden="true" />
                  <div>
                    <p className="inline-alert-title">YouTube inspection failed</p>
                    <p className="inline-alert-text">{youtubeError}</p>
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={runYouTubeInspection}
                  disabled={youtubeLoading}
                >
                  <RefreshCw size={14} aria-hidden="true" />
                  <span>Retry</span>
                </button>
              </div>
            )}

            {youtubeResult && (
              <div className="metadata-result-card" role="status" aria-live="polite">
                {youtubeResult.metadata_status === "available" ? (
                  <div className="youtube-preview-layout">
                    {safeThumbnailUrl && (
                      <img
                        src={safeThumbnailUrl}
                        alt={youtubeResult.title || `YouTube thumbnail for ${youtubeResult.video_id}`}
                        className="youtube-thumbnail"
                      />
                    )}
                    <div className="youtube-preview-details">
                      <div className="youtube-meta-badges">
                        <span className="backend-badge connected">
                          <CheckCircle2 size={12} aria-hidden="true" /> Metadata Available
                        </span>
                        <span className="summary-pill">Video ID: {youtubeResult.video_id}</span>
                      </div>

                      <h3 className="youtube-video-title">
                        {youtubeResult.title || "Untitled Video"}
                      </h3>

                      {youtubeResult.author_name && (
                        <p className="youtube-author">
                          Channel:{" "}
                          {safeAuthorUrl ? (
                            <a
                              href={safeAuthorUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-link"
                            >
                              {youtubeResult.author_name}
                            </a>
                          ) : (
                            <span>{youtubeResult.author_name}</span>
                          )}
                        </p>
                      )}

                      {safeWatchUrl && (
                        <div className="youtube-actions-row">
                          <a
                            href={safeWatchUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="btn btn-secondary btn-sm"
                          >
                            <ExternalLink size={14} aria-hidden="true" />
                            <span>Watch on YouTube</span>
                          </a>
                        </div>
                      )}
                    </div>
                  </div>
                ) : (
                  <div className="inline-alert warning">
                    <div className="inline-alert-content">
                      <Info size={18} aria-hidden="true" />
                      <div>
                        <p className="inline-alert-title">
                          Video recognized ({youtubeResult.video_id}) — status:{" "}
                          {youtubeResult.metadata_status}
                        </p>
                        <p className="inline-alert-text">{youtubeResult.status_message}</p>
                      </div>
                    </div>
                    {safeWatchUrl && (
                      <a
                        href={safeWatchUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="btn btn-secondary btn-sm"
                      >
                        <ExternalLink size={14} aria-hidden="true" />
                        <span>Watch on YouTube</span>
                      </a>
                    )}
                  </div>
                )}

                <div className="compliance-note">
                  <Info size={15} aria-hidden="true" />
                  <span>
                    Metadata inspection displays official public information via YouTube oEmbed and
                    does not provide a downloadable video file. To process media you own or hold
                    rights to, upload a local file in the Local File tab.
                  </span>
                </div>
              </div>
            )}
          </form>
        )}

        {/* Mode 2: Local File Inspection & Job Foundation */}
        {inputMode === "local" && (
          <div
            id="source-panel-local"
            role="tabpanel"
            aria-labelledby="source-tab-local"
            className="source-panel active-url"
          >
            <div className="source-panel-header">
              <span className="source-panel-label">
                <UploadCloud size={16} aria-hidden="true" />
                <span>Local Media Inspection &amp; Job Queue</span>
              </span>
              <span className="badge-available">Max {maxUploadMb} MB</span>
            </div>

            <div
              className={`dropzone ${isDragActive ? "drag-active" : ""} ${
                fileValidationError ? "has-error" : ""
              }`}
              onDragEnter={(event) => {
                event.preventDefault();
                if (!probeLoading && !jobSubmitting) {
                  setIsDragActive(true);
                }
              }}
              onDragOver={(event) => {
                event.preventDefault();
                if (!probeLoading && !jobSubmitting) {
                  setIsDragActive(true);
                }
              }}
              onDragLeave={(event) => {
                event.preventDefault();
                setIsDragActive(false);
              }}
              onDrop={handleDrop}
            >
              <input
                ref={fileInputRef}
                id="local-media-file-input"
                type="file"
                accept={FILE_INPUT_ACCEPT}
                onChange={handleFileInputChange}
                tabIndex={-1}
                aria-hidden="true"
                className="sr-only"
              />

              <div className="dropzone-icon" aria-hidden="true">
                <UploadCloud size={22} />
              </div>

              <div className="dropzone-copy">
                <p className="dropzone-title">
                  {selectedFile
                    ? selectedFile.name
                    : "Drag and drop a local video or audio file here"}
                </p>
                <p className="dropzone-subtitle">
                  {selectedFile
                    ? `${formatFileSize(selectedFile.size)} • Ready for FFprobe inspection or job submission`
                    : "Video: MP4, WebM, MOV, MKV • Audio: MP3, WAV, AAC, M4A, FLAC, OGG"}
                </p>
              </div>

              <div className="dropzone-actions">
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => fileInputRef.current?.click()}
                  disabled={probeLoading || jobSubmitting}
                >
                  <UploadCloud size={15} aria-hidden="true" />
                  <span>{selectedFile ? "Change File" : "Choose File"}</span>
                </button>

                {probeLoading ? (
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    onClick={cancelLocalProbe}
                  >
                    <X size={15} aria-hidden="true" />
                    <span>Cancel Probe</span>
                  </button>
                ) : (
                  selectedFile && (
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={handleClearFile}
                      disabled={jobSubmitting || cancellingJob}
                    >
                      <X size={15} aria-hidden="true" />
                      <span>Clear</span>
                    </button>
                  )
                )}

                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={runLocalProbe}
                  disabled={!selectedFile || probeLoading || jobSubmitting}
                >
                  {probeLoading ? (
                    <Loader2 size={15} className="spin-icon" aria-hidden="true" />
                  ) : (
                    <Search size={15} aria-hidden="true" />
                  )}
                  <span>{probeLoading ? "Inspecting..." : "Inspect Media"}</span>
                </button>
              </div>
            </div>

            {probeLoading && (
              <div className="inline-alert info" role="status" aria-live="polite">
                <div className="inline-alert-content">
                  <Loader2 size={18} className="spin-icon" aria-hidden="true" />
                  <div>
                    <p className="inline-alert-title">Uploading and inspecting media</p>
                    <p className="inline-alert-text">
                      Reading container and stream metadata with FFprobe. The staged file is deleted
                      immediately after inspection.
                    </p>
                  </div>
                </div>
              </div>
            )}

            {fileValidationError && (
              <p className="field-error" role="alert">
                <AlertCircle size={15} aria-hidden="true" />
                <span>{fileValidationError}</span>
              </p>
            )}

            {probeError && (
              <div className="inline-alert error" role="alert">
                <div className="inline-alert-content">
                  <AlertCircle size={18} aria-hidden="true" />
                  <div>
                    <p className="inline-alert-title">Media inspection failed</p>
                    <p className="inline-alert-text">{probeError}</p>
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={runLocalProbe}
                  disabled={!selectedFile || probeLoading}
                >
                  <RefreshCw size={14} aria-hidden="true" />
                  <span>Retry</span>
                </button>
              </div>
            )}

            {probeResult && (
              <div className="metadata-result-card" role="status" aria-live="polite">
                <div className="probe-header-row">
                  <div className="probe-file-identity">
                    <span className="probe-kind-icon" aria-hidden="true">
                      {probeResult.media_kind === "video" ? (
                        <FileVideo size={18} />
                      ) : (
                        <FileAudio size={18} />
                      )}
                    </span>
                    <div>
                      <p className="probe-filename">{probeResult.filename}</p>
                      <p className="probe-format-sub">
                        {probeResult.format_long_name || probeResult.format_name}
                      </p>
                    </div>
                  </div>
                  <span className="backend-badge connected">
                    <CheckCircle2 size={12} aria-hidden="true" /> FFprobe Verified
                  </span>
                </div>

                <dl className="probe-metadata-grid">
                  <div className="probe-stat">
                    <dt>Format</dt>
                    <dd>{probeResult.format_name}</dd>
                  </div>
                  <div className="probe-stat">
                    <dt>Duration</dt>
                    <dd>{formatDuration(probeResult.duration_seconds)}</dd>
                  </div>
                  <div className="probe-stat">
                    <dt>File Size</dt>
                    <dd>{formatFileSize(probeResult.file_size_bytes)}</dd>
                  </div>
                  <div className="probe-stat">
                    <dt>Video Codec</dt>
                    <dd>{probeResult.video_codec || "—"}</dd>
                  </div>
                  <div className="probe-stat">
                    <dt>Audio Codec</dt>
                    <dd>{probeResult.audio_codec || "—"}</dd>
                  </div>
                  <div className="probe-stat">
                    <dt>Resolution</dt>
                    <dd>
                      {probeResult.width && probeResult.height
                        ? `${probeResult.width} × ${probeResult.height}`
                        : "—"}
                    </dd>
                  </div>
                  <div className="probe-stat">
                    <dt>Frame Rate</dt>
                    <dd>{probeResult.frame_rate ? `${probeResult.frame_rate} fps` : "—"}</dd>
                  </div>
                  <div className="probe-stat">
                    <dt>Sample Rate</dt>
                    <dd>
                      {probeResult.audio_sample_rate
                        ? `${probeResult.audio_sample_rate.toLocaleString()} Hz`
                        : "—"}
                    </dd>
                  </div>
                  <div className="probe-stat">
                    <dt>Streams</dt>
                    <dd>
                      {probeResult.video_stream_count}V / {probeResult.audio_stream_count}A (
                      {probeResult.total_stream_count} total)
                    </dd>
                  </div>
                </dl>
              </div>
            )}

            {jobConnectionWarning && (
              <div className="inline-alert warning" role="status" aria-live="polite">
                <div className="inline-alert-content">
                  <AlertCircle size={18} aria-hidden="true" />
                  <div>
                    <p className="inline-alert-title">Polling connection warning</p>
                    <p className="inline-alert-text">{jobConnectionWarning}</p>
                  </div>
                </div>
              </div>
            )}

            {jobError && (
              <div className="inline-alert error" role="alert">
                <div className="inline-alert-content">
                  <AlertCircle size={18} aria-hidden="true" />
                  <div>
                    <p className="inline-alert-title">Job request error</p>
                    <p className="inline-alert-text">{jobError}</p>
                  </div>
                </div>
              </div>
            )}

            {activeJob && (
              <div className="metadata-result-card" role="status" aria-live="polite">
                <div className="probe-header-row">
                  <div className="probe-file-identity">
                    <span className="probe-kind-icon" aria-hidden="true">
                      {activeJob.media_kind === "video" ? (
                        <FileVideo size={18} />
                      ) : (
                        <FileAudio size={18} />
                      )}
                    </span>
                    <div>
                      <p className="probe-filename">
                        Job {activeJob.id}
                      </p>
                      <p className="probe-format-sub">
                        {activeJob.input_filename} → {activeJob.output_format} ({activeJob.quality_preset})
                      </p>
                    </div>
                  </div>
                  <span className={`job-status-badge status-${activeJob.status}`}>
                    {!isTerminalJobStatus(activeJob.status) && (
                      <Loader2 size={12} className="spin-icon" aria-hidden="true" />
                    )}
                    <span>{activeJob.status}</span>
                  </span>
                </div>

                <div className="job-progress-section">
                  <div className="job-progress-header">
                    <span>{JOB_PHASE_LABELS[activeJob.status] || activeJob.status}</span>
                    {activeJob.status === "processing" && !activeJob.duration_seconds ? (
                      <span>Encoding MP4...</span>
                    ) : (
                      <span>{activeJob.progress_percent ?? 0}%</span>
                    )}
                  </div>
                  <div
                    className="job-progress-track"
                    role="progressbar"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={activeJob.progress_percent ?? 0}
                    aria-label="MP4 conversion progress"
                  >
                    <div
                      className={`job-progress-fill ${
                        activeJob.status === "completed" ? "completed" : ""
                      }`}
                      style={{ width: `${activeJob.progress_percent ?? 0}%` }}
                    />
                  </div>
                </div>

                {activeJob.status === "completed" && (
                  <div className="inline-alert info">
                    <div className="inline-alert-content">
                      <CheckCircle2 size={17} aria-hidden="true" />
                      <div>
                        <p className="inline-alert-title">
                          {activeJob.output_filename || "Converted MP4"}
                        </p>
                        <p className="inline-alert-text">
                          Size: {formatFileSize(activeJob.output_size_bytes)} • Duration:{" "}
                          {formatDuration(activeJob.duration_seconds)} • Output verified via FFprobe
                        </p>
                      </div>
                    </div>
                  </div>
                )}

                {activeJob.error_code && (
                  <div
                    className={`inline-alert ${
                      activeJob.error_code === "CANCELLED_BY_USER" ||
                      activeJob.error_code === "CONVERSION_NOT_IMPLEMENTED"
                        ? "warning"
                        : "error"
                    }`}
                  >
                    <div className="inline-alert-content">
                      <Info size={17} aria-hidden="true" />
                      <div>
                        <p className="inline-alert-title">{activeJob.error_code}</p>
                        <p className="inline-alert-text">{activeJob.error_message}</p>
                      </div>
                    </div>
                  </div>
                )}

                <div className="job-actions-bar">
                  {activeJob.status === "completed" && activeJob.download_url && (
                    <button
                      type="button"
                      className="btn btn-primary btn-sm"
                      onClick={handleDownloadActiveJob}
                      disabled={downloadingJob}
                    >
                      {downloadingJob ? (
                        <Loader2 size={14} className="spin-icon" aria-hidden="true" />
                      ) : (
                        <Download size={14} aria-hidden="true" />
                      )}
                      <span>{downloadingJob ? "Downloading..." : "Download MP4"}</span>
                    </button>
                  )}

                  {!isTerminalJobStatus(activeJob.status) && (
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={handleCancelActiveJob}
                      disabled={cancellingJob}
                    >
                      <X size={14} aria-hidden="true" />
                      <span>{cancellingJob ? "Cancelling..." : "Cancel Job"}</span>
                    </button>
                  )}
                </div>
              </div>
            )}
          </div>
        )}

        {/* Output Format & Quality Selectors */}
        <div className="options-grid">
          <fieldset className="selector-fieldset">
            <legend className="selector-legend">
              {effectiveTargetMode === "video" ? "Target Video Format" : "Target Audio Format"}
            </legend>
            <div className="option-tiles">
              {availableFormats.map((option) => (
                <label key={option.value} className="option-label">
                  <input
                    type="radio"
                    name="outputFormat"
                    value={option.value}
                    disabled={Boolean(option.disabled)}
                    checked={selectedFormat === option.value && !option.disabled}
                    onChange={() => {
                      if (!option.disabled) {
                        setFormat(option.value);
                      }
                    }}
                    className="option-input"
                  />
                  <span className="option-card">
                    <span className="option-title">{option.label}</span>
                    <span className="option-meta">{option.meta}</span>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>

          <fieldset className="selector-fieldset">
            <legend className="selector-legend">Target Quality Preset</legend>
            <div className="option-tiles">
              {QUALITY_OPTIONS.map((option) => (
                <label key={option.value} className="option-label">
                  <input
                    type="radio"
                    name="outputQuality"
                    value={option.value}
                    checked={quality === option.value}
                    onChange={() => setQuality(option.value)}
                    className="option-input"
                  />
                  <span className="option-card">
                    <span className="option-title">{option.label}</span>
                    <span className="option-meta">{option.meta}</span>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>
        </div>

        <div className="permission-notice" role="note">
          <ShieldCheck size={18} className="permission-icon" aria-hidden="true" />
          <div className="permission-body">
            <p>
              <strong>Authorized Media Reminder:</strong> You may only inspect or queue media that
              you own or have explicit authorization to use. YouTube URL inspection uses official
              public metadata only.
            </p>
            {inputMode === "local" && (
              <label className="auth-checkbox-label">
                <input
                  type="checkbox"
                  checked={authorizationConfirmed}
                  onChange={(event) => {
                    setAuthorizationConfirmed(event.target.checked);
                    if (jobError) {
                      setJobError("");
                    }
                  }}
                />
                <span>
                  I confirm that I own this media file or hold explicit authorization to process it.
                </span>
              </label>
            )}
          </div>
        </div>

        <div className="workspace-actions">
          <div className="config-summary-pills" aria-label="Selected target configuration">
            <span className="summary-pill">
              Mode: {effectiveTargetMode === "video" ? "Video" : "Audio"}
            </span>
            <span className="summary-pill">
              Target Format: {isMp4TargetSupported ? selectedFormat : "MP4 Only (M6.3)"}
            </span>
            <span className="summary-pill">Preset: {quality}</span>
          </div>

          {inputMode === "local" ? (
            <button
              type="button"
              className="btn btn-primary"
              onClick={handleSubmitJob}
              disabled={
                !selectedFile ||
                !authorizationConfirmed ||
                !isMp4TargetSupported ||
                jobSubmitting ||
                probeLoading
              }
            >
              {jobSubmitting ? (
                <Loader2 size={16} className="spin-icon" aria-hidden="true" />
              ) : (
                <Play size={16} aria-hidden="true" />
              )}
              <span>{jobSubmitting ? "Uploading & Queuing..." : "Convert to MP4"}</span>
            </button>
          ) : (
            <span className="badge-upcoming">YouTube remains metadata-only</span>
          )}
        </div>
      </div>
    </section>
  );
}
