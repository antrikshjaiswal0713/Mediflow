export default function StatusCard({
  icon: Icon,
  title,
  value = "—",
  note,
  tone = "slate",
  tag = "Pending DB",
}) {
  return (
    <article className="status-card">
      <div className="status-card-top">
        <div className={`status-icon-wrap ${tone}`} aria-hidden="true">
          <Icon size={20} />
        </div>
        {tag && <span className="status-placeholder-tag">{tag}</span>}
      </div>

      <div className="status-card-body">
        <p className="status-card-title">{title}</p>
        <p className="status-card-value" aria-label={`${title}: ${value}`}>
          {value}
        </p>
        {note && <p className="status-card-note">{note}</p>}
      </div>
    </article>
  );
}
