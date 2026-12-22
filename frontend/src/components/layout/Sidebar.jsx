import { useEffect } from "react";
import {
  History,
  LayoutDashboard,
  Music2,
  Play,
  Settings,
  Video,
  X,
} from "lucide-react";

const NAV_ITEMS = [
  { id: "overview", label: "Overview", icon: LayoutDashboard },
  { id: "video-studio", label: "Video Studio", icon: Video },
  { id: "audio-studio", label: "Audio Studio", icon: Music2 },
  { id: "job-history", label: "Job History", icon: History },
  { id: "settings", label: "Settings", icon: Settings },
];

export default function Sidebar({
  activeSection,
  onSelectSection,
  isOpen,
  onClose,
  healthState,
}) {
  useEffect(() => {
    if (!isOpen) {
      return undefined;
    }

    function handleKeyDown(event) {
      if (event.key === "Escape") {
        onClose();
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [isOpen, onClose]);

  const healthLabel =
    healthState.status === "connected"
      ? `API Connected (${healthState.data?.status ?? "healthy"})`
      : healthState.status === "loading"
        ? "Checking API..."
        : "API Disconnected";

  function handleNavClick(sectionId) {
    onSelectSection(sectionId);
    onClose();
  }

  return (
    <>
      <div
        className={`sidebar-backdrop ${isOpen ? "open" : ""}`}
        aria-hidden="true"
        onClick={onClose}
      />

      <aside
        id="primary-sidebar"
        className={`sidebar ${isOpen ? "open" : ""}`}
        aria-label="Workspace navigation"
      >
        <div className="sidebar-top">
          <div className="sidebar-mobile-header">
            <div className="sidebar-mobile-brand">
              <span className="brand-mark" aria-hidden="true">
                <Play size={16} fill="currentColor" />
              </span>
              <span>Mediflow</span>
            </div>

            <button
              type="button"
              className="sidebar-close-btn"
              aria-label="Close navigation menu"
              onClick={onClose}
            >
              <X size={17} aria-hidden="true" />
            </button>
          </div>

          <nav aria-label="Main navigation">
            <p className="sidebar-section-label">Workspace</p>
            <ul className="sidebar-nav-list">
              {NAV_ITEMS.map(({ id, label, icon: Icon }) => {
                const isActive = activeSection === id;
                return (
                  <li key={id}>
                    <button
                      type="button"
                      className={`sidebar-nav-btn ${isActive ? "active" : ""}`}
                      aria-current={isActive ? "page" : undefined}
                      onClick={() => handleNavClick(id)}
                    >
                      <Icon size={18} aria-hidden="true" />
                      <span>{label}</span>
                      {isActive && <span className="sidebar-active-indicator" aria-hidden="true" />}
                    </button>
                  </li>
                );
              })}
            </ul>
          </nav>
        </div>

        <div className="sidebar-footer-card">
          <div className="sidebar-footer-header">
            <span className="sidebar-footer-title">Mediflow Studio</span>
            <span className="sidebar-milestone-badge">Inspector</span>
          </div>
          <p className="sidebar-footer-copy">
            Inspect official YouTube metadata and local media via FFprobe. Conversion queues launch
            in Milestone 6.
          </p>
          <div className="sidebar-health-line">
            <span className={`health-dot ${healthState.status}`} aria-hidden="true" />
            <span>{healthLabel}</span>
          </div>
        </div>
      </aside>
    </>
  );
}
