import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { get, post, subscribe, NETWORKS, METRICS, POLL_LABELS, STATE_LABELS, nodeState, formatAge, fmt } from "./api.js";
import NodeDetail from "./NodeDetail.jsx";

const key = (n) => `${n.network}/${n.node_id}`;

function useNow(ms = 1000) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

// Collapse bursts of events into one refresh
function useDebounced(fn, ms) {
  const t = useRef(null);
  return useCallback(() => {
    clearTimeout(t.current);
    t.current = setTimeout(fn, ms);
  }, [fn, ms]);
}

export default function App() {
  const now = useNow();
  const [connected, setConnected] = useState(false);
  const [nodes, setNodes] = useState([]);
  const [stats, setStats] = useState({ total: {}, by_network: {}, gateways: {} });
  const [polls, setPolls] = useState([]);
  const [rejections, setRejections] = useState([]);
  // Selected node is kept in the URL (#network/node_id): shareable link
  const [selected, setSelectedState] = useState(decodeURIComponent(window.location.hash.slice(1)) || null);
  const setSelected = (k) => {
    setSelectedState(k);
    window.history.replaceState(null, "", `#${encodeURIComponent(k)}`);
  };
  const [liveMeasure, setLiveMeasure] = useState(null);
  const [flash, setFlash] = useState({});

  const loadNodes = useCallback(() => get("/api/nodes").then(setNodes).catch(() => {}), []);
  const loadStats = useCallback(() => get("/api/stats").then(setStats).catch(() => {}), []);
  const loadAll = useCallback(() => {
    loadNodes();
    loadStats();
    get("/api/polls").then(setPolls).catch(() => {});
    get("/api/rejections?limit=30").then(setRejections).catch(() => {});
  }, [loadNodes, loadStats]);
  const refreshNodes = useDebounced(loadNodes, 400);
  const refreshStats = useDebounced(loadStats, 400);

  useEffect(() => {
    loadAll();
    // ?mode=polling : periodic HTTP requests instead of SSE (comparison, diapo 77)
    if (new URLSearchParams(window.location.search).get("mode") === "polling") {
      setConnected(true);
      const t = setInterval(loadAll, 3000);
      return () => clearInterval(t);
    }
    return subscribe(
      {
        hello: loadAll,
        measurement: (m) => {
          setLiveMeasure(m);
          setFlash((f) => ({ ...f, [key(m)]: Date.now() }));
          refreshNodes();
          refreshStats();
        },
        nodes: refreshNodes,
        stats: refreshStats,
        rejection: (r) => {
          setRejections((list) => [{ ...r, id: `${r.at}-${Math.random()}` }, ...list].slice(0, 30));
          refreshStats();
        },
        poll: (p) => setPolls((list) => [p, ...list.filter((x) => x.id !== p.id)].slice(0, 30)),
        gateways: (g) => setStats((s) => ({ ...s, gateways: g })),
      },
      setConnected
    );
  }, [loadAll, refreshNodes, refreshStats]);

  const lastPoll = useMemo(() => {
    const m = {};
    for (const p of [...polls].reverse()) m[key(p)] = p;
    return m;
  }, [polls]);

  const enriched = nodes.map((n) => ({ ...n, ...nodeState(n, now) }));
  const online = enriched.filter((n) => n.state === "online").length;
  const selectedNode = enriched.find((n) => key(n) === selected);

  const doPoll = async (n) => {
    try {
      const p = await post(`/api/nodes/${n.network}/${encodeURIComponent(n.node_id)}/poll`);
      setPolls((list) => [p, ...list.filter((x) => x.id !== p.id)].slice(0, 30));
    } catch (e) {
      alert(e.message);
    }
  };

  return (
    <div className="page">
      <header className="top">
        <div>
          <h1>Supervision IoT multi-réseaux</h1>
          <span className="sub">Thread · Zigbee · LoRaWAN — TP M2 DAS URCA</span>
        </div>
        <div className="gateways">
          {Object.entries(stats.gateways || {}).map(([g, s]) => (
            <span key={g} className={`chip ${s === "online" ? "ok" : "bad"}`}>{g} : {s}</span>
          ))}
          <span className={`chip ${connected ? "ok" : "bad"}`}>
            <span className={`dot ${connected ? "live" : ""}`} /> {connected ? "temps réel" : "déconnecté"}
          </span>
        </div>
      </header>

      <section className="kpis">
        <Kpi label="Nœuds en ligne" value={`${online} / ${enriched.length}`} />
        <Kpi label="Messages reçus" value={stats.total.received ?? 0} detail={stats.by_network} field="received" />
        <Kpi label="Rejetés (hors plage)" value={stats.total.rejected ?? 0} detail={stats.by_network} field="rejected" tone="bad" />
        <Kpi label="Dédoublonnés" value={stats.total.deduplicated ?? 0} detail={stats.by_network} field="deduplicated" tone="warn" />
      </section>

      <main className="grid">
        <div className="col">
          {Object.entries(NETWORKS).map(([net, meta]) => (
            <NetworkTable
              key={net}
              net={net}
              meta={meta}
              nodes={enriched.filter((n) => n.network === net)}
              lastPoll={lastPoll}
              flash={flash}
              now={now}
              selected={selected}
              onSelect={(n) => setSelected(key(n))}
              onPoll={doPoll}
            />
          ))}
        </div>
        <div className="col side">
          {selectedNode ? (
            <NodeDetail node={selectedNode} live={liveMeasure} />
          ) : (
            <div className="card empty">Cliquez sur un nœud pour afficher son historique.</div>
          )}
          <PollsPanel polls={polls} nodes={nodes} />
          <RejectionsPanel rejections={rejections} nodes={nodes} />
        </div>
      </main>
    </div>
  );
}

function Kpi({ label, value, detail, field, tone }) {
  return (
    <div className={`card kpi ${tone || ""}`}>
      <div className="kpi-label">{label}</div>
      <div className="kpi-value">{value}</div>
      {detail && (
        <div className="kpi-detail">
          {Object.keys(NETWORKS).map((n) => (
            <span key={n} style={{ color: NETWORKS[n].color }}>
              {NETWORKS[n].label} {detail[n]?.[field] ?? 0}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function linkText(n) {
  const l = n.last_link || {};
  const parts = [];
  if (l.rssi != null) parts.push(`${fmt(l.rssi, 0)} dBm`);
  if (l.snr != null) parts.push(`SNR ${fmt(l.snr, 1)}`);
  if (l.lqi != null) parts.push(n.network === "thread" ? `LQ ${fmt(l.lqi, 0)}/3` : `LQI ${fmt(l.lqi, 0)}`);
  if (l.gateways != null) parts.push(`${l.gateways} pass.`);
  return parts.length ? parts.join(" · ") : "n/d";
}

function NetworkTable({ net, meta, nodes, lastPoll, flash, now, selected, onSelect, onPoll }) {
  return (
    <div className="card">
      <h2 style={{ borderColor: meta.color }}>
        <span className="netdot" style={{ background: meta.color }} /> {meta.label}
        <span className="count">{nodes.length} nœud(s)</span>
      </h2>
      <table>
        <thead>
          <tr>
            <th>Nœud</th>
            <th>État</th>
            {Object.values(METRICS).map((m) => <th key={m.label} className="num">{m.label}</th>)}
            <th>Âge</th>
            <th>Liaison</th>
            <th>Interrogation</th>
          </tr>
        </thead>
        <tbody>
          {nodes.map((n) => {
            const k = key(n);
            const v = n.last_values || {};
            const p = lastPoll[k];
            const flashing = flash[k] && now - flash[k] < 1500;
            return (
              <tr key={k} className={`${selected === k ? "sel" : ""} ${flashing ? "flash" : ""}`} onClick={() => onSelect(n)}>
                <td>
                  <div className="name">{n.name || "?"}</div>
                  <div className="id">{n.node_id}{n.role ? ` · ${n.role}` : ""}</div>
                </td>
                <td><span className={`badge ${n.state}`}>{STATE_LABELS[n.state]}</span></td>
                {Object.entries(METRICS).map(([mk, m]) => (
                  <td key={mk} className="num">{fmt(v[mk], m.digits)} <small>{m.unit}</small></td>
                ))}
                <td className="age">{formatAge(n.age)}</td>
                <td className="link">{linkText(n)}</td>
                <td onClick={(e) => e.stopPropagation()}>
                  <button onClick={() => onPoll(n)} disabled={p && ["sent", "pending"].includes(p.state)}>
                    Interroger
                  </button>
                  {p && <span className={`poll ${p.state}`}>{POLL_LABELS[p.state]}</span>}
                </td>
              </tr>
            );
          })}
          {nodes.length === 0 && (
            <tr><td colSpan={9} className="muted">aucun nœud pour l'instant</td></tr>
          )}
        </tbody>
      </table>
    </div>
  );
}

function nodeName(nodes, network, id) {
  return nodes.find((n) => n.network === network && n.node_id === id)?.name || id;
}

function PollsPanel({ polls, nodes }) {
  return (
    <div className="card">
      <h3>Interrogations</h3>
      {polls.length === 0 && <div className="muted">aucune interrogation</div>}
      <ul className="list">
        {polls.slice(0, 10).map((p) => (
          <li key={p.id}>
            <div className="row">
              <b style={{ color: NETWORKS[p.network]?.color }}>{nodeName(nodes, p.network, p.node_id)}</b>
              <span className={`poll ${p.state}`}>{POLL_LABELS[p.state]}</span>
            </div>
            <div className="timeline">
              {(p.history || []).map((h, i) => (
                <span key={i} title={h.note || ""}>
                  {POLL_LABELS[h.state] || h.state} {new Date(h.at).toLocaleTimeString("fr-FR")}
                  {i < p.history.length - 1 ? " → " : ""}
                </span>
              ))}
            </div>
            {p.state === "success" && p.result && (
              <div className="muted small">
                {Object.entries(METRICS).map(([k, m]) => `${m.label} ${fmt(p.result[k], m.digits)} ${m.unit}`).join(" · ")}
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

function RejectionsPanel({ rejections, nodes }) {
  return (
    <div className="card">
      <h3>Messages rejetés</h3>
      {rejections.length === 0 && <div className="muted">aucun rejet</div>}
      <ul className="list">
        {rejections.slice(0, 10).map((r) => (
          <li key={r.id}>
            <div className="row">
              <b style={{ color: NETWORKS[r.network]?.color }}>{nodeName(nodes, r.network, r.node_id)}</b>
              <span className="muted small">{new Date(r.at).toLocaleTimeString("fr-FR")}</span>
            </div>
            <div className="small">{r.reason}</div>
          </li>
        ))}
      </ul>
    </div>
  );
}
