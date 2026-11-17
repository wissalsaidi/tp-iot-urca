// Small presentational components
import { STATE_LABELS, POLL_LABELS } from "./api.js";

export function Sparkline({ values, color, width = 120, height = 34 }) {
  const v = values.filter((x) => x != null);
  if (v.length < 2) return <svg width={width} height={height} className="spark" />;
  const min = Math.min(...v), max = Math.max(...v);
  const span = max - min || 1;
  const pts = v.map((y, i) => [(i / (v.length - 1)) * width, height - 3 - ((y - min) / span) * (height - 6)]);
  const line = pts.map((p, i) => `${i ? "L" : "M"}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
  const id = `g${color.replace("#", "")}`;
  return (
    <svg width={width} height={height} className="spark" viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none">
      <defs>
        <linearGradient id={id} x1="0" x2="0" y1="0" y2="1">
          <stop offset="0%" stopColor={color} stopOpacity="0.35" />
          <stop offset="100%" stopColor={color} stopOpacity="0" />
        </linearGradient>
      </defs>
      <path d={`${line} L${width},${height} L0,${height} Z`} fill={`url(#${id})`} />
      <path d={line} fill="none" stroke={color} strokeWidth="1.8" strokeLinejoin="round" />
      <circle cx={pts[pts.length - 1][0]} cy={pts[pts.length - 1][1]} r="2.6" fill={color} />
    </svg>
  );
}

export function SignalBars({ level, color = "#e2e8f0" }) {
  return (
    <span className="bars" title={`qualité de liaison ${level}/4`}>
      {[1, 2, 3, 4].map((i) => (
        <i key={i} style={{ height: 3 + i * 3, background: i <= level ? color : "var(--line)" }} />
      ))}
    </span>
  );
}

export function BatteryBar({ value }) {
  const v = Math.max(0, Math.min(100, value ?? 0));
  const color = v > 50 ? "var(--ok)" : v > 20 ? "var(--warn)" : "var(--bad)";
  return (
    <span className="battery" title={`batterie ${Math.round(v)} %`}>
      <span className="battery-fill" style={{ width: `${v}%`, background: color }} />
    </span>
  );
}

export function StatePill({ state }) {
  return (
    <span className={`pill ${state}`}>
      <span className="pill-dot" /> {STATE_LABELS[state]}
    </span>
  );
}

export function PollPill({ state }) {
  return <span className={`poll ${state}`}>{POLL_LABELS[state] || state}</span>;
}

export function Ring({ value, total, color, size = 54 }) {
  const r = (size - 8) / 2, c = 2 * Math.PI * r;
  const frac = total ? value / total : 0;
  return (
    <svg width={size} height={size} className="ring">
      <circle cx={size / 2} cy={size / 2} r={r} stroke="var(--line)" strokeWidth="6" fill="none" />
      <circle cx={size / 2} cy={size / 2} r={r} stroke={color} strokeWidth="6" fill="none"
        strokeDasharray={`${frac * c} ${c}`} strokeLinecap="round"
        transform={`rotate(-90 ${size / 2} ${size / 2})`} style={{ transition: "stroke-dasharray .6s" }} />
      <text x="50%" y="52%" dominantBaseline="middle" textAnchor="middle" className="ring-text">
        {value}/{total}
      </text>
    </svg>
  );
}
