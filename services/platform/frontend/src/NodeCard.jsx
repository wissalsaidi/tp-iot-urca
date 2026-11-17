import { Radio, Loader2 } from "lucide-react";
import { NETWORKS, METRICS, fmt, formatAge, signalBars, linkText } from "./api.js";
import { Sparkline, SignalBars, BatteryBar, StatePill, PollPill } from "./widgets.jsx";

export default function NodeCard({ node, history, poll, flash, selected, onOpen, onPoll }) {
  const net = NETWORKS[node.network];
  const v = node.last_values || {};
  const busy = poll && ["sent", "pending"].includes(poll.state);
  return (
    <article
      className={`node-card ${node.state} ${selected ? "selected" : ""} ${flash ? "flash" : ""}`}
      style={{ "--net": net.color }}
      onClick={onOpen}
    >
      <header>
        <div>
          <div className="node-name">{node.name || node.node_id}</div>
          <div className="node-id">{node.node_id}{node.role ? <span className="role">{node.role}</span> : null}</div>
        </div>
        <div className="pills">
          <StatePill state={node.state} />
          {poll && <PollPill state={poll.state} />}
        </div>
      </header>

      <div className="node-main">
        <div className="big">
          {fmt(v.temperature, 1)}<span className="unit">°C</span>
        </div>
        <Sparkline values={history.map((r) => r.temperature)} color={net.color} />
      </div>

      <div className="node-metrics">
        <div><span>{METRICS.humidity.short}</span><b>{fmt(v.humidity, 1)} %</b></div>
        <div><span>{METRICS.pressure.short}</span><b>{fmt(v.pressure, 0)} hPa</b></div>
        <div>
          <span>{METRICS.battery.short}</span>
          <b className="batt">{fmt(v.battery, 0)} % <BatteryBar value={v.battery} /></b>
        </div>
      </div>

      <footer>
        <span className="meta" title={linkText(node.network, node.last_link)}>
          <SignalBars level={signalBars(node.network, node.last_link)} color={net.color} />
          <span className="age">il y a {formatAge(node.age)}</span>
        </span>
        <span className="poll-zone" onClick={(e) => e.stopPropagation()}>
          <button className="btn small" onClick={onPoll} disabled={busy} title="Interroger le nœud">
            {busy ? <Loader2 size={14} className="spin" /> : <Radio size={14} />}
            Interroger
          </button>
        </span>
      </footer>
    </article>
  );
}
