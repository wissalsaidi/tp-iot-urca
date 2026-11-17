import { useEffect, useState } from "react";
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { get, NETWORKS, METRICS, STATE_LABELS, fmt, formatAge } from "./api.js";

export default function NodeDetail({ node, live }) {
  const [metric, setMetric] = useState("temperature");
  const [rows, setRows] = useState([]);
  const color = NETWORKS[node.network].color;

  useEffect(() => {
    get(`/api/nodes/${node.network}/${encodeURIComponent(node.node_id)}/history?limit=200`)
      .then(setRows)
      .catch(() => setRows([]));
  }, [node.network, node.node_id]);

  // Append live measurements of this node to the chart
  useEffect(() => {
    if (live && live.network === node.network && live.node_id === node.node_id) {
      setRows((r) => [...r.slice(-199), live]);
    }
  }, [live, node.network, node.node_id]);

  const m = METRICS[metric];
  const data = rows.map((r) => ({ t: new Date(r.ts).getTime(), v: r[metric], source: r.source }));
  const meta = node.meta || {};

  return (
    <div className="card detail">
      <h3>
        <span className="netdot" style={{ background: color }} /> {node.name}
        <span className={`badge ${node.state}`}>{STATE_LABELS[node.state]}</span>
      </h3>
      <div className="facts">
        <span>Réseau : <b>{NETWORKS[node.network].label}</b></span>
        <span>Identifiant : <code>{node.node_id}</code></span>
        {node.role && <span>Rôle : {node.role}</span>}
        {meta.ml_eid && <span>ML-EID : <code>{meta.ml_eid}</code></span>}
        {meta.network_address != null && <span>Adresse NWK : <code>0x{Number(meta.network_address).toString(16).padStart(4, "0")}</code></span>}
        {meta.dev_addr && <span>DevAddr : <code>{meta.dev_addr}</code></span>}
        <span>Période estimée : {node.period_s ? `${fmt(node.period_s, 0)} s` : "–"}</span>
        <span>Dernière mesure : il y a {formatAge(node.age)}</span>
        <span className="muted">en retard après {fmt(node.late_after_s, 0)} s, perdu après {fmt(node.lost_after_s, 0)} s</span>
      </div>
      <div className="tabs">
        {Object.entries(METRICS).map(([k, x]) => (
          <button key={k} className={k === metric ? "active" : ""} onClick={() => setMetric(k)}>{x.label}</button>
        ))}
      </div>
      <div className="chart">
        <ResponsiveContainer width="100%" height={240}>
          <LineChart data={data} margin={{ top: 8, right: 12, bottom: 4, left: 0 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="#e5e7eb" />
            <XAxis dataKey="t" type="number" domain={["dataMin", "dataMax"]} scale="time"
              tickFormatter={(t) => new Date(t).toLocaleTimeString("fr-FR")} fontSize={11} />
            <YAxis domain={["auto", "auto"]} fontSize={11} width={48} unit={` ${m.unit}`} />
            <Tooltip labelFormatter={(t) => new Date(t).toLocaleTimeString("fr-FR")}
              formatter={(v) => [`${fmt(v, m.digits + 1)} ${m.unit}`, m.label]} />
            <Line type="monotone" dataKey="v" stroke={color} strokeWidth={2} dot={{ r: 2 }} isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      </div>
      <div className="muted small">{rows.length} mesure(s) valides conservées · horodatage = réception par la passerelle</div>
    </div>
  );
}
