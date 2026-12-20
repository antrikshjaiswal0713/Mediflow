import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  FolderOpen,
  History,
  Layers,
  Loader2,
  Music2,
  Video,
} from "lucide-react";
import Header from "./components/layout/Header";
import Sidebar from "./components/layout/Sidebar";
import MediaWorkspace from "./components/media/MediaWorkspace";
import BackendStatus from "./components/ui/BackendStatus";
import StatusCard from "./components/ui/StatusCard";
import { getBackendHealth } from "./services/api";
import "./App.css";

const SUMMARY_CARDS = [
  {
    title: "Total jobs",
    value: "—",
    note: "Awaiting database integration",
    icon: Layers,
    tone: "navy",
  },
  {
    title: "Completed jobs",
    value: "—",
    note: "Populates after processing launches",
    icon: CheckCircle2,
    tone: "teal",
  },
  {
    title: "Processing jobs",
    value: "—",
    note: "Worker queue inactive in UI preview",
    icon: Loader2,
    tone: "blue",
  },
  {
    title: "Failed jobs",
    value: "—",
    note: "No execution errors recorded",
    icon: AlertTriangle,
    tone: "slate",
  },
];

const SECTION_META = {
  overview: {
    title: "Welcome to Mediflow",
    subtitle:
      "Everything media. One flow. Monitor backend readiness and configure video or audio jobs from a single workspace.",
  },
  "video-studio": {
    title: "Video Studio",
    subtitle:
      "Prepare video processing jobs in MP4, WebM, or MOV formats using authorized media URLs.",
  },
  "audio-studio": {
    title: "Audio Studio",
    subtitle:
      "Prepare audio processing jobs in MP3, WAV, or AAC formats with consistent quality presets.",
  },
  "job-history": {
    title: "Job History",
    subtitle:
      "Review queued, active, and completed jobs once persistent storage and job execution are connected.",
  },
  settings: {
    title: "Settings",
    subtitle:
      "Inspect workspace environment details, FastAPI health status, and authorized media guidelines.",
  },
};

export default function App() {
  const [activeSection, setActiveSection] = useState("overview");
  const [workspaceMode, setWorkspaceMode] = useState("video");
  const [isMobileNavOpen, setIsMobileNavOpen] = useState(false);
  const [healthState, setHealthState] = useState({
    status: "loading",
    data: null,
    error: "",
  });

  const checkHealth = useCallback(async () => {
    setHealthState((prev) => ({ ...prev, status: "loading", error: "" }));

    try {
      const data = await getBackendHealth();
      setHealthState({
        status: "connected",
        data,
        error: "",
      });
    } catch (err) {
      setHealthState({
        status: "error",
        data: null,
        error: err instanceof Error ? err.message : "Unable to connect to Mediflow backend",
      });
    }
  }, []);

  useEffect(() => {
    let active = true;

    getBackendHealth()
      .then((data) => {
        if (active) {
          setHealthState({ status: "connected", data, error: "" });
        }
      })
      .catch((err) => {
        if (active) {
          setHealthState({
            status: "error",
            data: null,
            error: err instanceof Error ? err.message : "Unable to connect to Mediflow backend",
          });
        }
      });

    return () => {
      active = false;
    };
  }, []);

  function handleSelectSection(sectionId) {
    setActiveSection(sectionId);
    if (sectionId === "video-studio") {
      setWorkspaceMode("video");
    } else if (sectionId === "audio-studio") {
      setWorkspaceMode("audio");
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

  const pageMeta = SECTION_META[activeSection] ?? SECTION_META.overview;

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
                {SUMMARY_CARDS.map((card) => (
                  <StatusCard
                    key={card.title}
                    icon={card.icon}
                    title={card.title}
                    value={card.value}
                    note={card.note}
                    tone={card.tone}
                  />
                ))}
              </section>

              <MediaWorkspace
                mode={workspaceMode}
                onModeChange={handleWorkspaceModeChange}
              />

              <section className="panel-card" aria-labelledby="recent-activity-heading">
                <div className="panel-header">
                  <div>
                    <h2 id="recent-activity-heading" className="panel-title">
                      Recent Activity
                    </h2>
                    <p className="panel-subtitle">
                      Live execution queue will populate once job processing is enabled.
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

                <div className="empty-state">
                  <div className="empty-state-icon" aria-hidden="true">
                    <Clock size={22} />
                  </div>
                  <h3 className="empty-state-title">No media jobs queued yet</h3>
                  <p className="empty-state-copy">
                    Summary metrics and job activity are intentionally shown as placeholders until
                    database tracking and processing endpoints are wired in future milestones.
                  </p>
                </div>
              </section>
            </>
          )}

          {(activeSection === "video-studio" || activeSection === "audio-studio") && (
            <>
              <MediaWorkspace
                mode={workspaceMode}
                onModeChange={handleWorkspaceModeChange}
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
                      Format reference for upcoming Mediflow media-engine integration.
                    </p>
                  </div>
                </div>

                <div className="settings-list">
                  {activeSection === "video-studio" ? (
                    <>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">MP4 (MPEG-4 Part 14)</p>
                          <p className="settings-row-hint">
                            Broadest playback compatibility across browsers, mobile, and desktop players.
                          </p>
                        </div>
                        <span className="settings-value-pill">
                          <Video size={12} aria-hidden="true" /> Default Video
                        </span>
                      </div>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">WebM</p>
                          <p className="settings-row-hint">
                            Open web media container tailored for streaming and browser delivery.
                          </p>
                        </div>
                        <span className="settings-value-pill">Web Optimized</span>
                      </div>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">MOV</p>
                          <p className="settings-row-hint">
                            Editing-friendly QuickTime container suited for post-production workflows.
                          </p>
                        </div>
                        <span className="settings-value-pill">Studio Editing</span>
                      </div>
                    </>
                  ) : (
                    <>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">MP3</p>
                          <p className="settings-row-hint">
                            Universal compressed audio format for podcasts, previews, and portable playback.
                          </p>
                        </div>
                        <span className="settings-value-pill">
                          <Music2 size={12} aria-hidden="true" /> Default Audio
                        </span>
                      </div>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">WAV</p>
                          <p className="settings-row-hint">
                            Uncompressed studio-grade PCM audio preserving full waveform fidelity.
                          </p>
                        </div>
                        <span className="settings-value-pill">Lossless</span>
                      </div>
                      <div className="settings-row">
                        <div>
                          <p className="settings-row-label">AAC</p>
                          <p className="settings-row-hint">
                            Modern high-efficiency audio coding at lower bitrates.
                          </p>
                        </div>
                        <span className="settings-value-pill">High Efficiency</span>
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
                    Processing Queue &amp; Archive
                  </h2>
                  <p className="panel-subtitle">
                    Honest empty state — job persistence is scheduled for a future milestone.
                  </p>
                </div>
                <span className="status-placeholder-tag">Database Pending</span>
              </div>

              <div className="empty-state">
                <div className="empty-state-icon" aria-hidden="true">
                  <FolderOpen size={24} />
                </div>
                <h3 className="empty-state-title">No job history available yet</h3>
                <p className="empty-state-copy">
                  Prepared jobs from this UI preview are not persisted or executed yet. Once the
                  backend job queue and database are integrated, all video and audio tasks will
                  appear here with live status tracking.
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
                        <p className="settings-row-hint">Local UI preview workspace</p>
                      </div>
                      <span className="settings-value-pill">Studio Workspace</span>
                    </div>
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Backend Health Endpoint</p>
                        <p className="settings-row-hint">FastAPI health integration</p>
                      </div>
                      <span className="settings-value-pill">/api/health</span>
                    </div>
                    <div className="settings-row">
                      <div>
                        <p className="settings-row-label">Job Persistence</p>
                        <p className="settings-row-hint">Database and queue connection</p>
                      </div>
                      <span className="settings-value-pill">Pending Milestone</span>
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
