import { useEffect, useState } from "react";
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { X } from "lucide-react";
import { get, NETWORKS, METRICS, POLL_LABELS, fmt, formatAge, linkText, time } from "./api.js";
import { Status, PollTag } from "./widgets.jsx";
function MetricChart({ rows, metric }) {
  const m = METRICS[metric];
  // A gap of more than 5 min (node or platform stopped) breaks the line instead of bridging it
  const data = [];
  for (const r of rows) {
    const t = new Date(r.ts).getTime();
    if (data.length && t - data[data.length - 1].t > 5 * 60 * 1000) data.push({ t: t - 1, v: null });
    data.push({ t, v: r[metric] });
  }
  const last = rows.length ? rows[rows.length - 1][metric] : null;
  return (
    <div className="chart">
      <div className="chart-head"><span>{m.label}</span><b>{fmt(last, m.digits)} {m.unit}</b></div>
      <ResponsiveContainer width="100%" height={110}>
        <LineChart data={data} margin={{ top: 4, right: 4, bottom: 0, left: 0 }}>
          <CartesianGrid stroke="rgba(190, 220, 255, .12)" vertical={false} />
          <XAxis dataKey="t" type="number" scale="time" domain={["dataMin", "dataMax"]}
            tickFormatter={(t) => new Date(t).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" })}
            stroke="#7f9cc4" fontSize={10} tickLine={false} axisLine={false} minTickGap={30} />
          <YAxis domain={["auto", "auto"]} stroke="#7f9cc4" fontSize={10} width={38} tickLine={false} axisLine={false}
            tickFormatter={(v) => fmt(v, m.digits)} />
          <Tooltip contentStyle={{ background: "#13305a", border: "1px solid rgba(190, 220, 255, .25)", borderRadius: 3, fontSize: 12, color: "#eef5ff" }}
            labelFormatter={time} formatter={(v) => [`${fmt(v, m.digits + 1)} ${m.unit}`, m.label]} />
          <Line type="monotone" dataKey="v" stroke="#eef5ff" strokeWidth={1.4} dot={false} isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export default function NodeDrawer({ node, live, polls, onClose, onPoll }) {
  const [rows, setRows] = useState([]);
  const net = NETWORKS[node.network];
  const meta = node.meta || {};
  const nodePolls = polls.filter((p) => p.network === node.network && p.node_id === node.node_id);
  const busy = nodePolls[0] && ["sent", "pending"].includes(nodePolls[0].state);

  useEffect(() => {
    get(`/api/nodes/${node.network}/${encodeURIComponent(node.node_id)}/history?limit=300`)
      .then(setRows)
      .catch(() => setRows([]));
  }, [node.network, node.node_id]);

  useEffect(() => {
    if (live && live.network === node.network && live.node_id === node.node_id) {
      setRows((r) => [...r.slice(-299), live]);
    }
  }, [live, node.network, node.node_id]);

  useEffect(() => {
    const onKey = (e) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const facts = [
    ["Réseau", net.label],
    ["Identifiant", node.node_id],
    ["Rôle", node.role],
    ["ML-EID", meta.ml_eid],
    ["Adresse NWK", meta.network_address != null ? `0x${Number(meta.network_address).toString(16).padStart(4, "0")}` : null],
    ["DevAddr", meta.dev_addr],
    ["Passerelles", meta.gateways_seen?.join(", ")],
    ["Liaison", linkText(node.network, node.last_link)],
    ["Dernière mesure valide", node.last_seen && new Date(node.last_seen).toLocaleTimeString("fr-FR")],
    ["Période", node.period_s ? `${fmt(node.period_s, 0)} s` : null],
    ["En retard après", `${fmt(node.late_after_s, 0)} s`],
    ["Perdu après", `${fmt(node.lost_after_s, 0)} s`],
  ].filter(([, v]) => v);

  return (
    <>
      <div className="backdrop" onClick={onClose} />
      <aside className="drawer">
        <header className="drawer-head">
          <div>
            <div className="eyebrow"><span className="ndot" style={{ background: net.color }} />{net.label}</div>
            <h2>{node.name}</h2>
            <div className="drawer-sub"><Status state={node.state} /><span className="muted">· vu il y a {formatAge(node.age)}</span></div>
          </div>
          <button className="icon-btn" onClick={onClose} title="Fermer (Échap)"><X size={16} /></button>
        </header>

        <button className="btn" onClick={onPoll} disabled={busy}>
          {busy ? `Interrogation ${POLL_LABELS[nodePolls[0].state]}…` : "Interroger ce nœud"}
        </button>

        <div className="charts">
          {Object.keys(METRICS).map((k) => <MetricChart key={k} rows={rows} metric={k} />)}
        </div>
        <p className="muted small">{rows.length} mesures valides. Horodatage : réception par la passerelle.</p>

        <h3>Informations</h3>
        <dl className="facts">
          {facts.map(([k, v]) => (<div key={k}><dt>{k}</dt><dd>{v}</dd></div>))}
        </dl>

        <h3>Interrogations</h3>
        {nodePolls.length === 0 && <p className="muted small">Aucune.</p>}
        {nodePolls.slice(0, 6).map((p) => (
          <div key={p.id} className="pollrow">
            <div className="row"><PollTag state={p.state} /><span className="muted small">{time(p.requested_at)}</span></div>
            <div className="small muted">
              {(p.history || []).map((h) => `${POLL_LABELS[h.state]} ${time(h.at)}`).join("  →  ")}
            </div>
          </div>
        ))}
      </aside>
    </>
  );
}
