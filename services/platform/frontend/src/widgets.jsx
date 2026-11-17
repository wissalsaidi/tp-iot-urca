// Small presentational components (kept deliberately plain)
import { STATE_LABELS, POLL_LABELS } from "./api.js";

export function Sparkline({ values, width = 96, height = 24 }) {
  const v = values.filter((x) => x != null);
  if (v.length < 2) return <svg width={width} height={height} />;
  const min = Math.min(...v), max = Math.max(...v);
  const span = max - min || 1;
  const d = v
    .map((y, i) => `${i ? "L" : "M"}${((i / (v.length - 1)) * width).toFixed(1)},${(height - 2 - ((y - min) / span) * (height - 4)).toFixed(1)}`)
    .join(" ");
  return (
    <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} className="spark">
      <path d={d} fill="none" stroke="currentColor" strokeWidth="1.25" strokeLinejoin="round" />
    </svg>
  );
}

export function SignalBars({ level }) {
  return (
    <span className="bars" title={`qualité de liaison ${level}/4`}>
      {[1, 2, 3, 4].map((i) => <i key={i} className={i <= level ? "on" : ""} style={{ height: 2 + i * 2.5 }} />)}
    </span>
  );
}

export function Status({ state }) {
  return <span className={`status ${state}`}><span className="sdot" />{STATE_LABELS[state]}</span>;
}

export function PollTag({ state }) {
  return <span className={`ptag ${state}`}>{POLL_LABELS[state] || state}</span>;
}
