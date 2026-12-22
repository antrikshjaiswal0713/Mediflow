import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Download,
  FolderOpen,
  History,
  Layers,
  Loader2,
  Music2,
  RefreshCw,
  Video,
  X,
} from "lucide-react";
import Header from "./components/layout/Header";
import Sidebar from "./components/layout/Sidebar";
import MediaWorkspace from "./components/media/MediaWorkspace";
import BackendStatus from "./components/ui/BackendStatus";
import StatusCard from "./components/ui/StatusCard";
import { cancelJob, downloadJobOutput, getBackendHealth, listJobs } from "./services/api";
import { isTerminalJobStatus } from "./utils/jobPolling";
import "./App.css";

const SECTION_META = {
  overview: {
    title: "Welcome to Mediflow",
    subtitle:
      "Everything media. One flow. Inspect YouTube URLs via official metadata, probe local media, and convert local videos to MP4.",
  },
  "video-studio": {
    title: "Video Studio",
    subtitle:
      "Inspect local video files via FFprobe and convert supported video uploads into H.264 / AAC MP4 outputs.",
  },
  "audio-studio": {
    title: "Audio Studio",
    subtitle:
      "Inspect local audio files via FFprobe. Dedicated audio output conversions launch in a future milestone.",
  },
  "job-history": {
    title: "Job History",
    subtitle:
      "Review persisted conversion jobs, live progress, and completed MP4 downloads scoped to your browser session.",
  },
  settings: {
    title: "Settings",
    subtitle:
      "Inspect workspace environment details, FastAPI health status, and authorized media guidelines.",
  },
};

function formatFileSizeShort(bytes) {
  if (typeof bytes !== "number" || Number.isNaN(bytes) || bytes < 0) {
    return null;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatDateTime(isoValue) {
  if (!isoValue) {
    return "—";
  }
  const parsed = new Date(isoValue);
  if (Number.isNaN(parsed.getTime())) {
    return "—";
  }
  return parsed.toLocaleString();
}

export default function App() {
  const [activeSection, setActiveSection] = useState("overview");
  const [workspaceMode, setWorkspaceMode] = useState("video");
  const [isMobileNavOpen, setIsMobileNavOpen] = useState(false);
  const [healthState, setHealthState] = useState({
    status: "loading",
    data: null,
    error: "",
  });
  const [jobsState, setJobsState] = useState({
    status: "loading",
    summary: null,
    items: [],
    error: "",
  });
  const [cancellingJobId, setCancellingJobId] = useState(null);
  const [downloadingJobId, setDownloadingJobId] = useState(null);

  const healthAbortRef = useRef(null);
  const healthRequestIdRef = useRef(0);
  const jobsAbortRef = useRef(null);
  const jobsRequestIdRef = useRef(0);

  const refreshJobs = useCallback(async () => {
    jobsAbortRef.current?.abort();
    const controller = new AbortController();
    jobsAbortRef.current = controller;
    const requestId = ++jobsRequestIdRef.current;

    setJobsState((prev) => ({
      ...prev,
      status: prev.summary ? "loaded" : "loading",
      error: "",
    }));

    try {
      const data = await listJobs({ limit: 20, offset: 0 }, { signal: controller.signal });
      if (requestId === jobsRequestIdRef.current) {
        setJobsState({
          status: "loaded",
          summary: data.summary ?? null,
          items: Array.isArray(data.items) ? data.items : [],
          error: "",
        });
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      if (requestId === jobsRequestIdRef.current) {
        setJobsState((prev) => ({
          ...prev,
          status: "error",
          error: err instanceof Error ? err.message : "Unable to load jobs.",
        }));
      }
    } finally {
      if (jobsAbortRef.current === controller) {
        jobsAbortRef.current = null;
      }
    }
  }, []);

  const checkHealth = useCallback(async () => {
    healthAbortRef.current?.abort();
    const controller = new AbortController();
    healthAbortRef.current = controller;
    const requestId = ++healthRequestIdRef.current;

    setHealthState((prev) => ({ ...prev, status: "loading", error: "" }));

    try {
      const data = await getBackendHealth({ signal: controller.signal });
      if (requestId === healthRequestIdRef.current) {
        setHealthState({
          status: "connected",
          data,
          error: "",
        });
        refreshJobs();
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      if (requestId === healthRequestIdRef.current) {
        setHealthState({
          status: "error",
          data: null,
          error: err instanceof Error ? err.message : "Unable to connect to Mediflow backend",
        });
      }
    } finally {
      if (healthAbortRef.current === controller) {
        healthAbortRef.current = null;
      }
    }
  }, [refreshJobs]);

  useEffect(() => {
    const controller = new AbortController();
    healthAbortRef.current = controller;
    const requestId = ++healthRequestIdRef.current;

    const jobsController = new AbortController();
    jobsAbortRef.current = jobsController;
    const jobsReqId = ++jobsRequestIdRef.current;

    getBackendHealth({ signal: controller.signal })
      .then((data) => {
        if (requestId === healthRequestIdRef.current) {
          setHealthState({ status: "connected", data, error: "" });
        }
      })
      .catch((err) => {
        if (err && err.name === "AbortError") {
          return;
        }
        if (requestId === healthRequestIdRef.current) {
          setHealthState({
            status: "error",
            data: null,
            error: err instanceof Error ? err.message : "Unable to connect to Mediflow backend",
          });
        }
      })
      .finally(() => {
        if (healthAbortRef.current === controller) {
          healthAbortRef.current = null;
        }
      });

    listJobs({ limit: 20, offset: 0 }, { signal: jobsController.signal })
      .then((data) => {
        if (jobsReqId === jobsRequestIdRef.current) {
          setJobsState({
            status: "loaded",
            summary: data.summary ?? null,
            items: Array.isArray(data.items) ? data.items : [],
            error: "",
          });
        }
      })
      .catch((err) => {
        if (err && err.name === "AbortError") {
          return;
        }
        if (jobsReqId === jobsRequestIdRef.current) {
          setJobsState({
            status: "error",
            summary: null,
            items: [],
            error: err instanceof Error ? err.message : "Unable to load jobs.",
          });
        }
      })
      .finally(() => {
        if (jobsAbortRef.current === jobsController) {
          jobsAbortRef.current = null;
        }
      });

    return () => {
      controller.abort();
      jobsController.abort();
    };
  }, []);

  const hasActiveHistoryJobs = jobsState.items.some((job) => !isTerminalJobStatus(job.status));

  useEffect(() => {
    if (!hasActiveHistoryJobs) {
      return undefined;
    }
    const timer = setInterval(() => {
      refreshJobs();
    }, 1200);
    return () => clearInterval(timer);
  }, [hasActiveHistoryJobs, refreshJobs]);

  function handleSelectSection(sectionId) {
    setActiveSection(sectionId);
    if (sectionId === "video-studio") {
      setWorkspaceMode("video");
    } else if (sectionId === "audio-studio") {
      setWorkspaceMode("audio");
    }
    if (sectionId === "job-history" || sectionId === "overview") {
      refreshJobs();
    }
  }

  function handleWorkspaceModeChange(nextMode) {
    setWorkspaceMode(nextMode);
    if (activeSection === "video-studio" && nextMode === "audio") {
      setActiveSection("audio-studio");
    } else if (activeSection === "audio-studio" && nextMode === "video") {
      setActiveSection("video-studio");
    }
  }

  async function handleCancelHistoryJob(jobId) {
    if (cancellingJobId) {
      return;
    }
    setCancellingJobId(jobId);
    try {
      await cancelJob(jobId);
      await refreshJobs();
    } catch (err) {
      const message = err instanceof Error ? err.message : "Unable to cancel job.";
      await refreshJobs();
      setJobsState((prev) => ({
        ...prev,
        error: message,
      }));
    } finally {
      setCancellingJobId(null);
    }
  }

  async function handleDownloadHistoryJob(job) {
    if (!job || job.status !== "completed" || !job.download_url || downloadingJobId) {
      return;
    }
    setDownloadingJobId(job.id);
    setJobsState((prev) => ({ ...prev, error: "" }));
    try {
      const { blob, filename } = await downloadJobOutput(
        job.id,
        job.output_filename || "mediflow_converted.mp4"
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
      const message = err instanceof Error ? err.message : "Unable to download MP4 output.";
      await refreshJobs();
      setJobsState((prev) => ({
        ...prev,
        error: message,
      }));
    } finally {
      setDownloadingJobId(null);
    }
  }

  const pageMeta = SECTION_META[activeSection] ?? SECTION_META.overview;
  const jobsSummary = jobsState.summary;
  const hasConnectedJobs = jobsState.status === "loaded" && jobsSummary !== null;

  const summaryCards = [
    {
      title: "Total jobs",
      value: hasConnectedJobs ? String(jobsSummary.total) : "—",
      note: hasConnectedJobs ? "Scoped to your session" : "Connect backend to load jobs",
      tag: hasConnectedJobs ? "Live DB" : "Offline",
      icon: Layers,
      tone: "navy",
    },
    {
      title: "Completed jobs",
      value: hasConnectedJobs ? String(jobsSummary.completed) : "—",
      note: hasConnectedJobs ? "Verified MP4 outputs" : "Connect backend to load jobs",
      tag: hasConnectedJobs ? "Live DB" : "Offline",
      icon: CheckCircle2,
      tone: "teal",
    },
    {
      title: "Processing jobs",
      value: hasConnectedJobs
        ? String(jobsSummary.queued + jobsSummary.validating + jobsSummary.processing)
        : "—",
      note: hasConnectedJobs ? "Queued or active in worker" : "Connect backend to load jobs",
      tag: hasConnectedJobs ? "Live DB" : "Offline",
      icon: Loader2,
      tone: "blue",
    },
    {
      title: "Failed jobs",
      value: hasConnectedJobs ? String(jobsSummary.failed) : "—",
      note: hasConnectedJobs ? "Validation or conversion errors" : "Connect backend to load jobs",
      tag: hasConnectedJobs ? "Live DB" : "Offline",
      icon: AlertTriangle,
      tone: "slate",
    },
  ];

  return (
    <div className="app-shell">
      <Sidebar
        activeSection={activeSection}
        onSelectSection={handleSelectSection}
        isOpen={isMobileNavOpen}
        onClose={() => setIsMobileNavOpen(false)}
        healthState={healthState}
      />

      <div className="app-main-area">
        <Header
          workspaceLabel="Studio Workspace"
          isMobileNavOpen={isMobileNavOpen}
          onToggleMobileNav={() => setIsMobileNavOpen((prev) => !prev)}
          onBrandClick={() => handleSelectSection("overview")}
        />

        <main className="dashboard-content">
          <div className="page-intro">
            <div className="page-intro-copy">
              <h1 className="page-title">{pageMeta.title}</h1>
              <p className="page-subtitle">{pageMeta.subtitle}</p>
            </div>
          </div>

          {activeSection === "overview" && (
            <>
              <BackendStatus healthState={healthState} onRetry={checkHealth} />

              <section className="stats-grid" aria-label="Job summary overview">
                {summaryCards.map((card) => (
                  <StatusCard
                    key={card.title}
                    icon={card.icon}
                    title={card.title}
                    value={card.value}
                    note={card.note}
                    tone={card.tone}
                    tag={card.tag}
                  />
                ))}
              </section>

              <MediaWorkspace
                mode={workspaceMode}
                onModeChange={handleWorkspaceModeChange}
                maxUploadMb={healthState.data?.capabilities?.max_upload_mb ?? 200}
                onJobsUpdated={refreshJobs}
              />

              <section className="panel-card" aria-labelledby="recent-activity-heading">
                <div className="panel-header">
                  <div>
                    <h2 id="recent-activity-heading" className="panel-title">
                      Recent Activity
                    </h2>
                    <p className="panel-subtitle">
                      Recent jobs persisted in SQLite for this browser session.
                    </p>
                  </div>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    onClick={() => handleSelectSection("job-history")}
                  >
                    <History size={15} aria-hidden="true" />
                    <span>View Job History</span>
                  </button>
                </div>

                {jobsState.items.length === 0 ? (
                  <div className="empty-state">
                    <div className="empty-state-icon" aria-hidden="true">
                      <Clock size={22} />
                    </div>
                    <h3 className="empty-state-title">No media jobs recorded yet</h3>
                    <p className="empty-state-copy">
                      Submit a local video or audio file above to inspect job persistence and
                      worker lifecycle states.
                    </p>
                  </div>
                ) : (
                  <div className="job-list-rows">
                    {jobsState.items.slice(0, 5).map((job) => (
                      <div key={job.id} className="job-list-row">
                        <div className="job-list-info">
                          <p className="job-list-name">{job.input_filename}</p>
                          <p className="job-list-meta">
                            {job.media_kind.toUpperCase()} → {job.output_format} ({job.quality_preset})
                            {job.status === "processing" ? ` • ${job.progress_percent}%` : ""}
                            {job.status === "completed" && formatFileSizeShort(job.output_size_bytes)
                              ? ` • ${formatFileSizeShort(job.output_size_bytes)}`
                              : ""}
                            {job.error_code ? ` • ${job.error_code}` : ""}
                          </p>
                        </div>
                        <div className="job-list-actions">
                          <span className={`job-status-badge status-${job.status}`}>
                            {job.status}
                          </span>
                          {job.status === "completed" && job.download_url && (
                            <button
                              type="button"
                              className="btn btn-primary btn-sm"
                              onClick={() => handleDownloadHistoryJob(job)}
                              disabled={downloadingJobId === job.id}
                            >
                              <Download size={13} aria-hidden="true" />
                              <span>
                                {downloadingJobId === job.id ? "Downloading..." : "Download"}
                              </span>
                            </button>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </section>
            </>
          )}

          {(activeSection === "video-studio" || activeSection === "audio-studio") && (
            <>
              <MediaWorkspace
                mode={workspaceMode}
                onModeChange={handleWorkspaceModeChange}
                maxUploadMb={healthState.data?.capabilities?.max_upload_mb ?? 200}
                onJobsUpdated={refreshJobs}
              />

              <section className="panel-card" aria-labelledby="studio-guide-heading">
                <div className="panel-header">
                  <div>
                    <h2 id="studio-guide-heading" className="panel-title">
                      {activeSection === "video-studio"
                        ? "Supported Video Containers"
                        : "Supported Audio Formats"}
                    </h2>
                    <p className="panel-subtitle">
                      Conversion format readiness in Milestone 6.3.
                    </p>
                  </div>
                </div>

                <div className="settings-list">
                  {activeSection === "video-studio" ? (
                    <>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">MP4 (H.264 / AAC)</p>
                          <p className="settings-row-hint">
                            Broadest playback compatibility across browsers, mobile, and desktop players.
                          </p>
                        </div>
                        <span className="settings-value-pill">
                          <Video size={12} aria-hidden="true" /> Active in M6.3
                        </span>
                      </div>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">WebM (VP9 / Opus)</p>
                          <p className="settings-row-hint">
                            Open web media container reserved for a later milestone.
                          </p>
                        </div>
                        <span className="settings-value-pill">Coming Later</span>
                      </div>
                    </>
                  ) : (
                    <>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">MP3</p>
                          <p className="settings-row-hint">
                            Audio conversion formats launch in a later milestone. Local FFprobe audio inspection is available now.
                          </p>
                        </div>
                        <span className="settings-value-pill">
                          <Music2 size={12} aria-hidden="true" /> Coming Later
                        </span>
                      </div>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">WAV</p>
                          <p className="settings-row-hint">
                            Uncompressed PCM conversion launches in a later milestone.
                          </p>
                        </div>
                        <span className="settings-value-pill">Coming Later</span>
                      </div>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">AAC</p>
                          <p className="settings-row-hint">
                            Audio-only AAC container export launches in a later milestone.
                          </p>
                        </div>
                        <span className="settings-value-pill">Coming Later</span>
                      </div>
                    </>
                  )}
                </div>
              </section>
            </>
          )}

          {activeSection === "job-history" && (
            <section className="panel-card" aria-labelledby="history-heading">
              <div className="panel-header">
                <div>
                  <h2 id="history-heading" className="panel-title">
                    Session Job History
                  </h2>
                  <p className="panel-subtitle">
                    Jobs persisted in SQLite and scoped exclusively to your browser cookie.
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={refreshJobs}
                >
                  <RefreshCw size={14} aria-hidden="true" />
                  <span>Refresh</span>
                </button>
              </div>

              {jobsState.error && (
                <div className="panel-body-padded">
                  <div className="inline-alert error" role="alert">
                    <div className="inline-alert-content">
                      <AlertTriangle size={18} aria-hidden="true" />
                      <div>
                        <p className="inline-alert-title">Unable to load job history</p>
                        <p className="inline-alert-text">{jobsState.error}</p>
                      </div>
                    </div>
                  </div>
                </div>
              )}

              {!jobsState.error && jobsState.items.length === 0 ? (
                <div className="empty-state">
                  <div className="empty-state-icon" aria-hidden="true">
                    <FolderOpen size={24} />
                  </div>
                  <h3 className="empty-state-title">No job history recorded yet</h3>
                  <p className="empty-state-copy">
                    Submit a local video file in the workspace to validate via FFprobe and convert to MP4.
                  </p>
                  <div className="empty-state-action">
                    <button
                      type="button"
                      className="btn btn-primary"
                      onClick={() => handleSelectSection("overview")}
                    >
                      Return to Dashboard Overview
                    </button>
                  </div>
                </div>
              ) : (
                <div className="job-list-rows">
                  {jobsState.items.map((job) => (
                    <div key={job.id} className="job-list-row">
                      <div className="job-list-info">
                        <p className="job-list-name">{job.input_filename}</p>
                        <p className="job-list-meta">
                          {job.id} • {job.media_kind.toUpperCase()} → {job.output_format} (
                          {job.quality_preset})
                          {job.status === "processing" ? ` • ${job.progress_percent}%` : ""}
                          {job.status === "completed" && formatFileSizeShort(job.output_size_bytes)
                            ? ` • ${formatFileSizeShort(job.output_size_bytes)}`
                            : ""}
                          {" "}• {formatDateTime(job.created_at)}
                        </p>
                        {job.error_message && (
                          <p className="job-list-error">
                            {job.error_code ? `${job.error_code}: ` : ""}
                            {job.error_message}
                          </p>
                        )}
                      </div>

                      <div className="job-list-actions">
                        <span className={`job-status-badge status-${job.status}`}>
                          {job.status}
                        </span>
                        {job.status === "completed" && job.download_url && (
                          <button
                            type="button"
                            className="btn btn-primary btn-sm"
                            onClick={() => handleDownloadHistoryJob(job)}
                            disabled={downloadingJobId === job.id}
                          >
                            <Download size={13} aria-hidden="true" />
                            <span>
                              {downloadingJobId === job.id ? "Downloading..." : "Download MP4"}
                            </span>
                          </button>
                        )}
                        {!isTerminalJobStatus(job.status) && (
                          <button
                            type="button"
                            className="btn btn-secondary btn-sm"
                            onClick={() => handleCancelHistoryJob(job.id)}
                            disabled={cancellingJobId === job.id}
                          >
                            <X size={13} aria-hidden="true" />
                            <span>
                              {cancellingJobId === job.id ? "Cancelling..." : "Cancel"}
                            </span>
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>
          )}

          {activeSection === "settings" && (
            <>
              <BackendStatus healthState={healthState} onRetry={checkHealth} />

              <section className="settings-grid" aria-label="Workspace settings">
                <article className="panel-card">
                  <div className="panel-header">
                    <div>
                      <h2 className="panel-title">Workspace Environment</h2>
                      <p className="panel-subtitle">Current client configuration details</p>
                    </div>
                  </div>
                  <div className="settings-list">
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Active Workspace</p>
                        <p className="settings-row-hint">Local UI workspace</p>
                      </div>
                      <span className="settings-value-pill">Studio Workspace</span>
                    </div>
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Backend Health Endpoint</p>
                        <p className="settings-row-hint">FastAPI readiness &amp; FFprobe check</p>
                      </div>
                      <span className="settings-value-pill">/api/health</span>
                    </div>
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Maximum Upload Size</p>
                        <p className="settings-row-hint">Configured backend chunked upload limit</p>
                      </div>
                      <span className="settings-value-pill">
                        {healthState.data?.capabilities?.max_upload_mb ?? 200} MB
                      </span>
                    </div>
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Job Conversion &amp; Persistence</p>
                        <p className="settings-row-hint">SQLite WAL metadata + FFmpeg MP4 engine</p>
                      </div>
                      <span className="settings-value-pill">Active (M6.3)</span>
                    </div>
                  </div>
                </article>

                <article className="panel-card">
                  <div className="panel-header">
                    <div>
                      <h2 className="panel-title">Media Policy &amp; Defaults</h2>
                      <p className="panel-subtitle">Standard workspace guidelines</p>
                    </div>
                  </div>
                  <div className="settings-list">
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Default Video Container</p>
                        <p className="settings-row-hint">Initial selection in Video Studio</p>
                      </div>
                      <span className="settings-value-pill">MP4 • High</span>
                    </div>
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Default Audio Container</p>
                        <p className="settings-row-hint">Initial selection in Audio Studio</p>
                      </div>
                      <span className="settings-value-pill">MP3 • High</span>
                    </div>
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Authorized Content Policy</p>
                        <p className="settings-row-hint">
                          Process only user-owned or explicitly licensed media
                        </p>
                      </div>
                      <span className="settings-value-pill">Enforced</span>
                    </div>
                  </div>
                </article>
              </section>
            </>
          )}
        </main>
      </div>
    </div>
  );
}
