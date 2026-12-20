import { useRef, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Link2,
  Music2,
  ShieldCheck,
  SlidersHorizontal,
  UploadCloud,
  Video,
  X,
} from "lucide-react";

const VIDEO_FORMATS = [
  { value: "MP4", label: "MP4", meta: "Standard H.264" },
  { value: "WebM", label: "WebM", meta: "Web optimized" },
  { value: "MOV", label: "MOV", meta: "QuickTime format" },
];

const AUDIO_FORMATS = [
  { value: "MP3", label: "MP3", meta: "Portable stereo" },
  { value: "WAV", label: "WAV", meta: "Lossless PCM" },
  { value: "AAC", label: "AAC", meta: "Efficient stream" },
];

const QUALITY_OPTIONS = [
  { value: "High", label: "High", meta: "Best fidelity" },
  { value: "Medium", label: "Medium", meta: "Balanced size" },
  { value: "Low", label: "Low", meta: "Compact file" },
];

function validateMediaUrl(rawValue) {
  const trimmed = rawValue.trim();
  if (!trimmed) {
    return "Enter a media source URL to configure this job.";
  }

  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "Only http:// or https:// media URLs are supported.";
    }
    return "";
  } catch {
    return "Enter a valid URL starting with http:// or https://.";
  }
}

export default function MediaWorkspace({ mode = "video", onModeChange }) {
  const [sourceUrl, setSourceUrl] = useState("");
  const [format, setFormat] = useState(mode === "audio" ? "MP3" : "MP4");
  const [quality, setQuality] = useState("High");
  const [validationError, setValidationError] = useState("");
  const [preparedJob, setPreparedJob] = useState(null);
  const urlInputRef = useRef(null);

  const availableFormats = mode === "audio" ? AUDIO_FORMATS : VIDEO_FORMATS;
  const selectedFormat = availableFormats.some((item) => item.value === format)
    ? format
    : availableFormats[0].value;

  const activePreparedJob =
    preparedJob && preparedJob.mode === mode ? preparedJob : null;

  function switchMode(nextMode) {
    if (nextMode === mode) {
      return;
    }
    onModeChange?.(nextMode);
    setFormat(nextMode === "audio" ? "MP3" : "MP4");
    setValidationError("");
    setPreparedJob(null);
  }

  function handleTabKeyDown(event) {
    if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
      event.preventDefault();
      switchMode(mode === "video" ? "audio" : "video");
    }
  }

  function handleUrlChange(event) {
    setSourceUrl(event.target.value);
    if (validationError) {
      setValidationError("");
    }
    if (preparedJob) {
      setPreparedJob(null);
    }
  }

  function handleClearInput() {
    setSourceUrl("");
    setValidationError("");
    setPreparedJob(null);
    urlInputRef.current?.focus();
  }

  function handleFormatChange(nextFormat) {
    setFormat(nextFormat);
    if (preparedJob) {
      setPreparedJob(null);
    }
  }

  function handleQualityChange(nextQuality) {
    setQuality(nextQuality);
    if (preparedJob) {
      setPreparedJob(null);
    }
  }

  function handlePrepareJob(event) {
    event.preventDefault();
    const error = validateMediaUrl(sourceUrl);

    if (error) {
      setValidationError(error);
      setPreparedJob(null);
      urlInputRef.current?.focus();
      return;
    }

    setValidationError("");
    setPreparedJob({
      mode,
      format: selectedFormat,
      quality,
      sourceUrl: sourceUrl.trim(),
    });
  }

  const inputDescribedBy = validationError
    ? "media-url-error media-url-hint"
    : "media-url-hint";

  return (
    <section className="workspace-card" aria-labelledby="workspace-heading">
      <div className="workspace-header">
        <div className="workspace-title-group">
          <h2 id="workspace-heading" className="workspace-title">
            Media Workspace
          </h2>
          <p className="workspace-description">
            Choose a media mode, target format, and quality preset to prepare your processing job.
          </p>
        </div>

        <div
          className="mode-tabs"
          role="tablist"
          aria-label="Media processing mode"
          onKeyDown={handleTabKeyDown}
        >
          <button
            id="tab-video"
            type="button"
            role="tab"
            aria-selected={mode === "video"}
            aria-controls="workspace-panel"
            className={`mode-tab ${mode === "video" ? "active" : ""}`}
            onClick={() => switchMode("video")}
          >
            <Video size={16} className="mode-tab-icon" aria-hidden="true" />
            <span>Video</span>
          </button>

          <button
            id="tab-audio"
            type="button"
            role="tab"
            aria-selected={mode === "audio"}
            aria-controls="workspace-panel"
            className={`mode-tab ${mode === "audio" ? "active" : ""}`}
            onClick={() => switchMode("audio")}
          >
            <Music2 size={16} className="mode-tab-icon" aria-hidden="true" />
            <span>Audio</span>
          </button>
        </div>
      </div>

      <form
        id="workspace-panel"
        role="tabpanel"
        aria-labelledby={mode === "video" ? "tab-video" : "tab-audio"}
        className="workspace-form"
        onSubmit={handlePrepareJob}
        noValidate
      >
        <div className="source-section-grid">
          <div className="source-panel active-url">
            <div className="source-panel-header">
              <label htmlFor="media-source-url" className="source-panel-label">
                <Link2 size={16} aria-hidden="true" />
                <span>Media Source URL</span>
              </label>
              <span className="badge-available">URL Input</span>
            </div>

            <div className="url-input-row">
              <div className="url-input-wrapper">
                <Link2 size={16} className="url-input-icon" aria-hidden="true" />
                <input
                  ref={urlInputRef}
                  id="media-source-url"
                  name="sourceUrl"
                  type="url"
                  className={`url-input ${validationError ? "has-error" : ""}`}
                  placeholder={
                    mode === "video"
                      ? "https://example.com/media/project-cut.mp4"
                      : "https://example.com/media/master-track.wav"
                  }
                  value={sourceUrl}
                  onChange={handleUrlChange}
                  aria-invalid={Boolean(validationError)}
                  aria-describedby={inputDescribedBy}
                />
              </div>

              <button
                type="button"
                className="btn btn-secondary"
                onClick={handleClearInput}
                disabled={!sourceUrl && !validationError && !activePreparedJob}
              >
                <X size={16} aria-hidden="true" />
                <span>Clear</span>
              </button>
            </div>

            {validationError && (
              <p id="media-url-error" className="field-error" role="alert">
                <AlertCircle size={15} aria-hidden="true" />
                <span>{validationError}</span>
              </p>
            )}

            <p id="media-url-hint" className="field-hint">
              Enter a direct HTTP or HTTPS link to a media file you own or are authorized to
              process.
            </p>
          </div>

          <div className="source-panel future-upload" aria-disabled="true">
            <div>
              <div className="source-panel-header">
                <span className="source-panel-label">
                  <UploadCloud size={16} aria-hidden="true" />
                  <span>Local File Upload</span>
                </span>
                <span className="badge-upcoming">Future Milestone</span>
              </div>

              <div className="upload-placeholder-body">
                <span className="upload-placeholder-icon" aria-hidden="true">
                  <UploadCloud size={18} />
                </span>
                <p className="upload-placeholder-text">
                  Direct local file upload and drag-and-drop ingestion are planned for an upcoming
                  milestone and are not active yet.
                </p>
              </div>
            </div>

            <button
              type="button"
              className="upload-disabled-btn"
              disabled
              aria-disabled="true"
            >
              <UploadCloud size={14} aria-hidden="true" />
              <span>Local upload coming soon</span>
            </button>
          </div>
        </div>

        <div className="options-grid">
          <fieldset className="selector-fieldset">
            <legend className="selector-legend">
              {mode === "video" ? "Video Output Format" : "Audio Output Format"}
            </legend>
            <div className="option-tiles">
              {availableFormats.map((option) => (
                <label key={option.value} className="option-label">
                  <input
                    type="radio"
                    name="outputFormat"
                    value={option.value}
                    checked={selectedFormat === option.value}
                    onChange={() => handleFormatChange(option.value)}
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
            <legend className="selector-legend">Output Quality</legend>
            <div className="option-tiles">
              {QUALITY_OPTIONS.map((option) => (
                <label key={option.value} className="option-label">
                  <input
                    type="radio"
                    name="outputQuality"
                    value={option.value}
                    checked={quality === option.value}
                    onChange={() => handleQualityChange(option.value)}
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
          <p>
            <strong>Authorized Media Reminder:</strong> You may only process media that you own or
            have explicit authorization and rights to use.
          </p>
        </div>

        <div className="workspace-actions">
          <div className="config-summary-pills" aria-label="Selected configuration summary">
            <span className="summary-pill">
              Mode: {mode === "video" ? "Video" : "Audio"}
            </span>
            <span className="summary-pill">Format: {selectedFormat}</span>
            <span className="summary-pill">Quality: {quality}</span>
          </div>

          <div className="action-buttons">
            <button type="submit" className="btn btn-primary">
              <SlidersHorizontal size={16} aria-hidden="true" />
              <span>Prepare Job</span>
            </button>
          </div>
        </div>

        {activePreparedJob && (
          <div className="prepared-notice" role="status" aria-live="polite">
            <div className="prepared-notice-body">
              <CheckCircle2 size={20} className="prepared-notice-icon" aria-hidden="true" />
              <div>
                <p className="prepared-notice-title">
                  Job configuration ready (UI preview only)
                </p>
                <p className="prepared-notice-text">
                  Media processing and download execution are coming in a later milestone. No
                  network fetch, conversion, or background job was started.
                </p>
                <div className="prepared-notice-meta">
                  <span className="prepared-chip">
                    Mode: {activePreparedJob.mode === "video" ? "Video" : "Audio"}
                  </span>
                  <span className="prepared-chip">Format: {activePreparedJob.format}</span>
                  <span className="prepared-chip">Quality: {activePreparedJob.quality}</span>
                  <span className="prepared-chip" title={activePreparedJob.sourceUrl}>
                    URL: {activePreparedJob.sourceUrl}
                  </span>
                </div>
              </div>
            </div>

            <button
              type="button"
              className="notice-dismiss-btn"
              aria-label="Dismiss preview notice"
              onClick={() => setPreparedJob(null)}
            >
              <X size={16} aria-hidden="true" />
            </button>
          </div>
        )}
      </form>
    </section>
  );
}
