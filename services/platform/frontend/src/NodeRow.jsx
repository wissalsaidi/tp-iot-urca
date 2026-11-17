import { NETWORKS, fmt, formatAge, signalBars, linkText } from "./api.js";
import { Sparkline, SignalBars, Status, PollTag } from "./widgets.jsx";

// One table row per node
export default function NodeRow({ node, history, poll, flash, selected, onOpen, onPoll }) {
  const v = node.last_values || {};
  const busy = poll && ["sent", "pending"].includes(poll.state);
  const lowBattery = v.battery != null && v.battery < 20;
  return (
    <tr className={`${selected ? "selected" : ""} ${flash ? "flash" : ""} ${node.state}`} onClick={onOpen}>
      <td><Status state={node.state} /></td>
      <td>
        <div className="nname">{node.name || node.node_id}</div>
        <div className="nid">{node.node_id}</div>
      </td>
      <td className="muted">{node.role || "–"}</td>
      <td className="num strong">{fmt(v.temperature, 1)} °C</td>
      <td className="spark-cell"><Sparkline values={history.map((r) => r.temperature)} /></td>
      <td className="num">{fmt(v.humidity, 1)} %</td>
      <td className="num">{fmt(v.pressure, 0)} hPa</td>
      <td className={`num ${lowBattery ? "bad" : ""}`}>{fmt(v.battery, 0)} %</td>
      <td title={linkText(node.network, node.last_link)}><SignalBars level={signalBars(node.network, node.last_link)} /></td>
      <td className="num muted">{formatAge(node.age)}</td>
      <td className="actions" onClick={(e) => e.stopPropagation()}>
        {poll && <PollTag state={poll.state} />}
        <button className="link-btn" onClick={onPoll} disabled={busy}>{busy ? "…" : "Interroger"}</button>
      </td>
    </tr>
  );
}

export function NetworkTable({ network, children, count }) {
  return (
    <section className="block">
      <h2><span className="ndot" style={{ background: NETWORKS[network].color }} />{NETWORKS[network].label}
        <span className="muted"> {count}</span><span className="hint">{NETWORKS[network].desc}</span></h2>
      <table className="nodes">
        {/* fixed widths: the three network tables stay aligned */}
        <colgroup>
          <col style={{ width: 96 }} /><col /><col style={{ width: 92 }} /><col style={{ width: 72 }} />
          <col style={{ width: 104 }} /><col style={{ width: 80 }} /><col style={{ width: 84 }} />
          <col style={{ width: 70 }} /><col style={{ width: 58 }} /><col style={{ width: 78 }} /><col style={{ width: 150 }} />
        </colgroup>
        <thead>
          <tr>
            <th style={{ width: 92 }}>État</th><th>Nœud</th><th>Rôle</th><th className="num">Temp.</th><th />
            <th className="num">Humidité</th><th className="num">Pression</th><th className="num">Batterie</th>
            <th>Liaison</th><th className="num">Vu il y a</th><th />
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </section>
  );
}
