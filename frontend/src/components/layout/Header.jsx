import { useEffect, useRef, useState } from "react";
import { Bell, Layers, Menu, Play, User, X } from "lucide-react";

export default function Header({
  workspaceLabel = "Studio Workspace",
  isMobileNavOpen,
  onToggleMobileNav,
  onBrandClick,
}) {
  const [openMenu, setOpenMenu] = useState(null);
  const actionsRef = useRef(null);

  useEffect(() => {
    if (!openMenu) {
      return undefined;
    }

    function handleOutsideClick(event) {
      if (actionsRef.current && !actionsRef.current.contains(event.target)) {
        setOpenMenu(null);
      }
    }

    function handleEscape(event) {
      if (event.key === "Escape") {
        setOpenMenu(null);
      }
    }

    document.addEventListener("mousedown", handleOutsideClick);
    document.addEventListener("keydown", handleEscape);
    return () => {
      document.removeEventListener("mousedown", handleOutsideClick);
      document.removeEventListener("keydown", handleEscape);
    };
  }, [openMenu]);

  function togglePopover(menuName) {
    setOpenMenu((prev) => (prev === menuName ? null : menuName));
  }

  return (
    <header className="app-header">
      <div className="header-left">
        <button
          type="button"
          className="mobile-menu-btn"
          aria-label={isMobileNavOpen ? "Close navigation menu" : "Open navigation menu"}
          aria-expanded={isMobileNavOpen}
          aria-controls="primary-sidebar"
          onClick={onToggleMobileNav}
        >
          {isMobileNavOpen ? <X size={19} aria-hidden="true" /> : <Menu size={19} aria-hidden="true" />}
        </button>

        <button
          type="button"
          className="brand-link"
          onClick={onBrandClick}
          aria-label="Mediflow Overview"
        >
          <span className="brand-mark" aria-hidden="true">
            <Play size={18} fill="currentColor" />
          </span>
          <span className="brand-text">
            <span className="brand-name">Mediflow</span>
            <span className="brand-tagline">Everything media. One flow.</span>
          </span>
        </button>
      </div>

      <div className="header-right" ref={actionsRef}>
        <div className="workspace-pill" title="Active workspace">
          <span className="workspace-dot" aria-hidden="true" />
          <Layers size={14} aria-hidden="true" />
          <span>{workspaceLabel}</span>
        </div>

        <div className="header-popover-anchor">
          <button
            type="button"
            className="header-icon-btn"
            aria-label="Notifications"
            aria-expanded={openMenu === "notifications"}
            onClick={() => togglePopover("notifications")}
          >
            <Bell size={18} aria-hidden="true" />
          </button>

          {openMenu === "notifications" && (
            <div className="header-popover" role="region" aria-label="Notifications">
              <p className="popover-title">Notifications</p>
              <p className="popover-text">
                No notifications yet. Job completion and error alerts will appear here once
                background processing is connected.
              </p>
              <p className="popover-meta">UI preview state • Milestone 5</p>
            </div>
          )}
        </div>

        <div className="header-popover-anchor">
          <button
            type="button"
            className="profile-btn"
            aria-label="User profile placeholder"
            aria-expanded={openMenu === "profile"}
            onClick={() => togglePopover("profile")}
          >
            <span className="profile-avatar" aria-hidden="true">
              <User size={15} />
            </span>
            <span className="profile-label">Workspace User</span>
          </button>

          {openMenu === "profile" && (
            <div className="header-popover" role="region" aria-label="User profile placeholder">
              <p className="popover-title">Workspace User</p>
              <p className="popover-text">
                Local preview profile placeholder. Account sign-in and workspace permissions will be
                introduced in a later milestone.
              </p>
              <p className="popover-meta">Workspace: {workspaceLabel}</p>
            </div>
          )}
        </div>
      </div>
    </header>
  );
}
