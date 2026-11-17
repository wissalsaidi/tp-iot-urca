import { useEffect, useState } from "react";
import { Area, AreaChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { X, Radio, Loader2 } from "lucide-react";
import { get, NETWORKS, METRICS, POLL_LABELS, fmt, formatAge, linkText, time } from "./api.js";
import { StatePill, PollPill } from "./widgets.jsx";

function MetricChart({ rows, metric }) {
  const m = METRICS[metric];
  const data = rows.map((r) => ({ t: new Date(r.ts).getTime(), v: r[metric], source: r.source }));
  const last = data.length ? data[data.length - 1].v : null;
  return (
    <div className="chart-box">
      <div className="chart-head">
        <span>{m.label}</span>
        <b style={{ color: m.color }}>{fmt(last, m.digits)} {m.unit}</b>
      </div>
      <ResponsiveContainer width="100%" height={120}>
        <AreaChart data={data} margin={{ top: 4, right: 4, bottom: 0, left: 0 }}>
          <defs>
            <linearGradient id={`f-${metric}`} x1="0" x2="0" y1="0" y2="1">
              <stop offset="0%" stopColor={m.color} stopOpacity={0.35} />
              <stop offset="100%" stopColor={m.color} stopOpacity={0} />
            </linearGradient>
          </defs>
          <CartesianGrid stroke="#1e293b" vertical={false} />
          <XAxis dataKey="t" type="number" scale="time" domain={["dataMin", "dataMax"]}
            tickFormatter={(t) => new Date(t).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" })}
            stroke="#475569" fontSize={10} tickLine={false} />
          <YAxis domain={["auto", "auto"]} stroke="#475569" fontSize={10} width={40} tickLine={false} axisLine={false} />
          <Tooltip contentStyle={{ background: "#0f172a", border: "1px solid #334155", borderRadius: 8, fontSize: 12 }}
            labelFormatter={time} formatter={(v) => [`${fmt(v, m.digits + 1)} ${m.unit}`, m.label]} />
          <Area type="monotone" dataKey="v" stroke={m.color} strokeWidth={2} fill={`url(#f-${metric})`}
            isAnimationActive={false} dot={false} />
        </AreaChart>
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
    ["ML-EID (adresse stable)", meta.ml_eid],
    ["Adresse NWK", meta.network_address != null ? `0x${Number(meta.network_address).toString(16).padStart(4, "0")}` : null],
    ["DevAddr", meta.dev_addr],
    ["Passerelles", meta.gateways_seen?.join(", ")],
    ["Liaison", linkText(node.network, node.last_link)],
    ["Période estimée", node.period_s ? `${fmt(node.period_s, 0)} s` : null],
    ["Seuils", `en retard > ${fmt(node.late_after_s, 0)} s · perdu > ${fmt(node.lost_after_s, 0)} s`],
    ["Vu pour la première fois", node.first_seen && new Date(node.first_seen).toLocaleString("fr-FR")],
  ].filter(([, v]) => v);

  return (
    <>
      <div className="backdrop" onClick={onClose} />
      <aside className="drawer" style={{ "--net": net.color }}>
        <header className="drawer-head">
          <div>
            <div className="eyebrow" style={{ color: net.color }}>{net.label}</div>
            <h2>{node.name}</h2>
            <div className="drawer-sub">
              <StatePill state={node.state} /> <span>dernière mesure il y a {formatAge(node.age)}</span>
            </div>
          </div>
          <button className="icon-btn" onClick={onClose} title="Fermer (Échap)"><X size={18} /></button>
        </header>

        <button className="btn primary wide" onClick={onPoll} disabled={busy}>
          {busy ? <Loader2 size={16} className="spin" /> : <Radio size={16} />}
          {busy ? `Interrogation ${POLL_LABELS[nodePolls[0].state]}…` : "Interroger ce nœud"}
        </button>

        <div className="charts">
          {Object.keys(METRICS).map((k) => <MetricChart key={k} rows={rows} metric={k} />)}
        </div>
        <div className="muted small center">{rows.length} mesures valides · horodatage = réception par la passerelle</div>

        <h3>Informations</h3>
        <dl className="facts">
          {facts.map(([k, v]) => (
            <div key={k}><dt>{k}</dt><dd>{v}</dd></div>
          ))}
        </dl>

        <h3>Interrogations de ce nœud</h3>
        {nodePolls.length === 0 && <div className="muted small">aucune</div>}
        <ul className="poll-list">
          {nodePolls.slice(0, 6).map((p) => (
            <li key={p.id}>
              <div className="row"><PollPill state={p.state} /><span className="muted small">{time(p.requested_at)}</span></div>
              <ol className="steps">
                {(p.history || []).map((h, i) => (
                  <li key={i} className={h.state} title={h.note || ""}>
                    <b>{POLL_LABELS[h.state]}</b> {time(h.at)}{h.note ? <span className="note"> · {h.note}</span> : null}
                  </li>
                ))}
              </ol>
            </li>
          ))}
        </ul>
      </aside>
    </>
  );
}
