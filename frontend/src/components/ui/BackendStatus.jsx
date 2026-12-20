import { AlertCircle, CheckCircle2, Loader2, RefreshCw } from "lucide-react";

export default function BackendStatus({ healthState, onRetry }) {
  const { status, data, error } = healthState;

  return (
    <section
      className={`backend-status-card ${status}`}
      aria-live="polite"
      aria-label="Backend connection status"
    >
      <div className="backend-status-left">
        <div className={`backend-status-icon ${status}`} aria-hidden="true">
          {status === "loading" && <Loader2 size={19} className="spin-icon" />}
          {status === "connected" && <CheckCircle2 size={19} />}
          {status === "error" && <AlertCircle size={19} />}
        </div>

        <div>
          <div className="backend-status-title-row">
            <h2 className="backend-status-heading">FastAPI Backend</h2>
            <span className={`backend-badge ${status}`}>
              {status === "loading" && "Connecting"}
              {status === "connected" && `Connected (${data?.status ?? "healthy"})`}
              {status === "error" && "Unavailable"}
            </span>
          </div>

          <p className="backend-status-detail">
            {status === "loading" && "Checking health endpoint at http://127.0.0.1:8000/api/health..."}
            {status === "connected" &&
              `${data?.service ?? "Mediflow Backend"} • v${data?.version ?? "0.1.0"} ready for health verification.`}
            {status === "error" &&
              `${error || "Unable to connect to Mediflow backend"}. Start the FastAPI server or retry when available.`}
          </p>
        </div>
      </div>

      <button
        type="button"
        className="btn btn-secondary btn-sm"
        onClick={onRetry}
        disabled={status === "loading"}
      >
        <RefreshCw
          size={14}
          className={status === "loading" ? "spin-icon" : ""}
          aria-hidden="true"
        />
        <span>{status === "loading" ? "Checking..." : "Refresh Status"}</span>
      </button>
    </section>
  );
}
