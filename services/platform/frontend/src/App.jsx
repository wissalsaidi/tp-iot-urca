import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity, AlertTriangle, CheckCircle2, Copy, LayoutDashboard, ListChecks, Radio, ScrollText,
  Search, Server, Wifi, WifiOff, XCircle,
} from "lucide-react";
import { get, post, subscribe, NETWORKS, POLL_LABELS, STATE_LABELS, nodeKey, nodeState, fmt, time } from "./api.js";
import { Ring, PollPill } from "./widgets.jsx";
import NodeCard from "./NodeCard.jsx";
import NodeDrawer from "./NodeDrawer.jsx";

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

const SPARK_POINTS = 40;

export default function App() {
  const now = useNow();
  const [view, setView] = useState("supervision");
  const [connected, setConnected] = useState(false);
  const [nodes, setNodes] = useState([]);
  const [stats, setStats] = useState({ total: {}, by_network: {}, gateways: {} });
  const [polls, setPolls] = useState([]);
  const [rejections, setRejections] = useState([]);
  const [history, setHistory] = useState({});
  const [feed, setFeed] = useState([]);
  const [toasts, setToasts] = useState([]);
  const [flash, setFlash] = useState({});
  const [filter, setFilter] = useState("all");
  const [query, setQuery] = useState("");
  const [liveMeasure, setLiveMeasure] = useState(null);
  // Selected node kept in the URL (#network/node_id): shareable link
  const [selected, setSelectedState] = useState(decodeURIComponent(window.location.hash.slice(1)) || null);
  const setSelected = useCallback((k) => {
    setSelectedState(k);
    window.history.replaceState(null, "", k ? `#${encodeURIComponent(k)}` : window.location.pathname + window.location.search);
  }, []);

  const pushFeed = useCallback((item) => {
    setFeed((f) => [{ id: `${Date.now()}-${Math.random()}`, at: new Date().toISOString(), ...item }, ...f].slice(0, 80));
  }, []);
  const toast = useCallback((item) => {
    const id = `${Date.now()}-${Math.random()}`;
    setToasts((t) => [...t, { id, ...item }].slice(-4));
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 5000);
  }, []);

  // ------------------------------------------------------------ data
  const loadNodes = useCallback(() => get("/api/nodes").then(setNodes).catch(() => {}), []);
  const loadStats = useCallback(() => get("/api/stats").then(setStats).catch(() => {}), []);
  const loadAll = useCallback(() => {
    loadNodes();
    loadStats();
    get("/api/polls?limit=50").then(setPolls).catch(() => {});
    get("/api/rejections?limit=50").then(setRejections).catch(() => {});
  }, [loadNodes, loadStats]);
  const refreshNodes = useDebounced(loadNodes, 400);
  const refreshStats = useDebounced(loadStats, 400);

  // Sparkline history of every node, loaded once
  const histLoaded = useRef(new Set());
  useEffect(() => {
    for (const n of nodes) {
      const k = nodeKey(n);
      if (histLoaded.current.has(k)) continue;
      histLoaded.current.add(k);
      get(`/api/nodes/${n.network}/${encodeURIComponent(n.node_id)}/history?limit=${SPARK_POINTS}`)
        .then((rows) => setHistory((h) => ({ ...h, [k]: rows })))
        .catch(() => {});
    }
  }, [nodes]);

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
          const k = nodeKey(m);
          setLiveMeasure(m);
          setHistory((h) => ({ ...h, [k]: [...(h[k] || []), m].slice(-SPARK_POINTS) }));
          setFlash((f) => ({ ...f, [k]: Date.now() }));
          refreshNodes();
          refreshStats();
        },
        nodes: refreshNodes,
        stats: refreshStats,
        rejection: (r) => {
          setRejections((list) => [{ ...r, id: `${r.at}-${Math.random()}` }, ...list].slice(0, 50));
          pushFeed({ kind: "rejection", network: r.network, node_id: r.node_id, text: r.reason });
          refreshStats();
        },
        poll: (p) => {
          setPolls((list) => [p, ...list.filter((x) => x.id !== p.id)].slice(0, 50));
          pushFeed({ kind: `poll-${p.state}`, network: p.network, node_id: p.node_id,
            text: `interrogation ${POLL_LABELS[p.state]}` });
          if (p.state === "success" || p.state === "expired") {
            toast({ kind: p.state, network: p.network, node_id: p.node_id, text: `Interrogation ${POLL_LABELS[p.state]}` });
          }
        },
        gateways: (g) => setStats((s) => ({ ...s, gateways: g })),
      },
      setConnected
    );
  }, [loadAll, refreshNodes, refreshStats, pushFeed, toast]);

  // ------------------------------------------------------- derived
  const enriched = useMemo(() => nodes.map((n) => ({ ...n, ...nodeState(n, now) })), [nodes, now]);
  const names = useMemo(() => Object.fromEntries(nodes.map((n) => [nodeKey(n), n.name || n.node_id])), [nodes]);
  const nameOf = (network, id) => names[`${network}/${id}`] || id;

  // Node state transitions (en ligne / en retard / perdu) -> feed + toast
  const prevStates = useRef(null);
  useEffect(() => {
    if (!enriched.length) return;
    const cur = Object.fromEntries(enriched.map((n) => [nodeKey(n), n.state]));
    if (prevStates.current) {
      for (const n of enriched) {
        const before = prevStates.current[nodeKey(n)];
        if (before && before !== n.state) {
          pushFeed({ kind: `state-${n.state}`, network: n.network, node_id: n.node_id,
            text: `${STATE_LABELS[before].toLowerCase()} → ${STATE_LABELS[n.state].toLowerCase()}` });
          if (n.state !== "late") toast({ kind: n.state, network: n.network, node_id: n.node_id, text: `Nœud ${STATE_LABELS[n.state].toLowerCase()}` });
        }
      }
    }
    prevStates.current = cur;
  }, [enriched, pushFeed, toast]);

  const lastPoll = useMemo(() => {
    const m = {};
    for (const p of [...polls].reverse()) m[nodeKey(p)] = p;
    return m;
  }, [polls]);

  const visible = enriched.filter((n) =>
    (filter === "all" || n.network === filter) &&
    (!query || `${n.name} ${n.node_id} ${n.role}`.toLowerCase().includes(query.toLowerCase())));
  const online = enriched.filter((n) => n.state === "online").length;
  const selectedNode = enriched.find((n) => nodeKey(n) === selected);

  const doPoll = async (n) => {
    try {
      const p = await post(`/api/nodes/${n.network}/${encodeURIComponent(n.node_id)}/poll`);
      setPolls((list) => [p, ...list.filter((x) => x.id !== p.id)].slice(0, 50));
      pushFeed({ kind: "poll-sent", network: n.network, node_id: n.node_id, text: "interrogation envoyée" });
    } catch (e) {
      toast({ kind: "failed", network: n.network, node_id: n.node_id, text: e.message });
    }
  };

  // ------------------------------------------------------------ view
  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">
          <div className="logo"><Activity size={20} /></div>
          <div>
            <div className="brand-title">IoT Supervision</div>
            <div className="brand-sub">M2 DAS · URCA</div>
          </div>
        </div>
        <nav>
          <NavItem icon={LayoutDashboard} label="Supervision" active={view === "supervision"} onClick={() => setView("supervision")} />
          <NavItem icon={ListChecks} label="Interrogations" active={view === "polls"} onClick={() => setView("polls")}
            badge={polls.filter((p) => ["sent", "pending"].includes(p.state)).length || null} />
          <NavItem icon={ScrollText} label="Journal" active={view === "log"} onClick={() => setView("log")}
            badge={stats.total.rejected || null} tone="bad" />
        </nav>
        <div className="side-block">
          <div className="side-title">Passerelles</div>
          <GatewayLine name="thread-br" state={stats.gateways?.["thread-br"]} color={NETWORKS.thread.color} />
          <GatewayLine name="zigbee-coordinator" state={stats.gateways?.["zigbee-coordinator"]} color={NETWORKS.zigbee.color} />
          <GatewayLine name="ChirpStack (2 passerelles)" state={enriched.some((n) => n.network === "lorawan" && n.state === "online") ? "online" : "offline"} color={NETWORKS.lorawan.color} />
        </div>
        <div className={`live ${connected ? "on" : ""}`}>
          {connected ? <Wifi size={14} /> : <WifiOff size={14} />}
          {connected ? "Flux temps réel actif" : "Reconnexion…"}
        </div>
      </aside>

      <main className="content">
        {view === "supervision" && (
          <>
            <section className="kpis">
              <Kpi icon={Server} label="Nœuds en ligne" value={`${online}/${enriched.length}`}
                sub={`${enriched.filter((n) => n.state === "late").length} en retard · ${enriched.filter((n) => n.state === "lost").length} perdu(s)`} />
              <Kpi icon={Activity} label="Messages reçus" value={stats.total.received ?? 0} by={stats.by_network} field="received" />
              <Kpi icon={XCircle} label="Rejetés (hors plage)" value={stats.total.rejected ?? 0} by={stats.by_network} field="rejected" tone="bad" />
              <Kpi icon={Copy} label="Dédoublonnés" value={stats.total.deduplicated ?? 0} by={stats.by_network} field="deduplicated" tone="warn" />
            </section>

            <section className="networks">
              {Object.entries(NETWORKS).map(([key, net]) => {
                const ns = enriched.filter((n) => n.network === key);
                const c = stats.by_network?.[key] || {};
                return (
                  <button key={key} className={`net-card ${filter === key ? "active" : ""}`} style={{ "--net": net.color }}
                    onClick={() => setFilter(filter === key ? "all" : key)}>
                    <Ring value={ns.filter((n) => n.state === "online").length} total={ns.length} color={net.color} />
                    <div className="net-info">
                      <div className="net-name">{net.label}</div>
                      <div className="net-desc">{net.desc}</div>
                      <div className="net-stats">
                        <span>{c.received ?? 0} reçus</span>
                        <span className="bad">{c.rejected ?? 0} rejetés</span>
                        <span className="warn">{c.deduplicated ?? 0} doublons</span>
                      </div>
                    </div>
                  </button>
                );
              })}
            </section>

            <div className="layout">
              <section>
                <div className="toolbar">
                  <div className="chips">
                    {["all", ...Object.keys(NETWORKS)].map((k) => (
                      <button key={k} className={`chip ${filter === k ? "active" : ""}`} onClick={() => setFilter(k)}
                        style={k !== "all" ? { "--net": NETWORKS[k].color } : undefined}>
                        {k === "all" ? "Tous" : NETWORKS[k].label}
                      </button>
                    ))}
                  </div>
                  <label className="search">
                    <Search size={14} />
                    <input placeholder="Rechercher un nœud…" value={query} onChange={(e) => setQuery(e.target.value)} />
                  </label>
                </div>

                {Object.keys(NETWORKS).filter((k) => filter === "all" || filter === k).map((k) => {
                  const list = visible.filter((n) => n.network === k);
                  if (!list.length) return null;
                  return (
                    <div key={k} className="group">
                      <div className="group-title" style={{ "--net": NETWORKS[k].color }}>
                        <span className="dot" /> {NETWORKS[k].label}<span className="muted"> · {list.length} nœud(s)</span>
                      </div>
                      <div className="grid">
                        {list.map((n) => (
                          <NodeCard key={nodeKey(n)} node={n} history={history[nodeKey(n)] || []} poll={lastPoll[nodeKey(n)]}
                            flash={flash[nodeKey(n)] && now - flash[nodeKey(n)] < 1200}
                            selected={selected === nodeKey(n)} onOpen={() => setSelected(nodeKey(n))} onPoll={() => doPoll(n)} />
                        ))}
                      </div>
                    </div>
                  );
                })}
                {!visible.length && <div className="empty">Aucun nœud ne correspond.</div>}
              </section>

              <aside className="feed card">
                <div className="card-title"><Activity size={15} /> Activité en direct</div>
                <Feed items={feed} nameOf={nameOf} onOpen={setSelected} />
              </aside>
            </div>
          </>
        )}

        {view === "polls" && <PollsView polls={polls} nameOf={nameOf} onOpen={setSelected} />}
        {view === "log" && <LogView rejections={rejections} feed={feed} nameOf={nameOf} onOpen={setSelected} />}
      </main>

      {selectedNode && (
        <NodeDrawer node={selectedNode} live={liveMeasure} polls={polls} onClose={() => setSelected(null)}
          onPoll={() => doPoll(selectedNode)} />
      )}

      <div className="toasts">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.kind}`} style={{ "--net": NETWORKS[t.network]?.color }}>
            {t.kind === "success" || t.kind === "online" ? <CheckCircle2 size={18} /> : <AlertTriangle size={18} />}
            <div>
              <b>{nameOf(t.network, t.node_id)}</b>
              <div>{t.text}</div>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

function NavItem({ icon: Icon, label, active, onClick, badge, tone }) {
  return (
    <button className={`nav-item ${active ? "active" : ""}`} onClick={onClick}>
      <Icon size={17} /> <span>{label}</span>
      {badge ? <span className={`nav-badge ${tone || ""}`}>{badge}</span> : null}
    </button>
  );
}

function GatewayLine({ name, state, color }) {
  const ok = state === "online";
  return (
    <div className="gw">
      <span className="gw-dot" style={{ background: ok ? color : "var(--bad)" }} />
      <span className="gw-name">{name}</span>
      <span className={`gw-state ${ok ? "" : "bad"}`}>{ok ? "en ligne" : state || "?"}</span>
    </div>
  );
}

function Kpi({ icon: Icon, label, value, sub, by, field, tone }) {
  return (
    <div className={`kpi card ${tone || ""}`}>
      <div className="kpi-top"><span>{label}</span><Icon size={18} /></div>
      <div className="kpi-value">{value}</div>
      {sub && <div className="kpi-sub">{sub}</div>}
      {by && (
        <div className="kpi-sub split">
          {Object.entries(NETWORKS).map(([k, n]) => (
            <span key={k}><i style={{ background: n.color }} />{by[k]?.[field] ?? 0}</span>
          ))}
        </div>
      )}
    </div>
  );
}

const FEED_ICON = {
  rejection: XCircle, "state-lost": AlertTriangle, "state-late": AlertTriangle, "state-online": CheckCircle2,
  "poll-success": CheckCircle2, "poll-expired": AlertTriangle, "poll-failed": XCircle,
};

function Feed({ items, nameOf, onOpen }) {
  if (!items.length) return <div className="muted small pad">Les changements d'état, interrogations et rejets apparaîtront ici.</div>;
  return (
    <ul className="feed-list">
      {items.map((e) => {
        const Icon = FEED_ICON[e.kind] || Radio;
        return (
          <li key={e.id} className={e.kind} onClick={() => e.node_id && onOpen(`${e.network}/${e.node_id}`)}>
            <Icon size={15} className="feed-icon" />
            <div>
              <div><b style={{ color: NETWORKS[e.network]?.color }}>{nameOf(e.network, e.node_id)}</b> <span className="muted">{time(e.at)}</span></div>
              <div className="feed-text">{e.text}</div>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

function PollsView({ polls, nameOf, onOpen }) {
  return (
    <section className="card">
      <div className="card-title"><ListChecks size={15} /> Interrogations ({polls.length})</div>
      <p className="muted small">Requête identique pour les trois réseaux : <code>POST /api/nodes/&#123;réseau&#125;/&#123;id&#125;/poll</code>.
        Thread : GET CoAP · Zigbee : lecture d'attributs ZCL · LoRaWAN : message descendant livré après le prochain uplink (classe A).</p>
      <table className="table">
        <thead><tr><th>Nœud</th><th>Réseau</th><th>Demandée</th><th>État</th><th>Déroulement</th><th>Résultat</th></tr></thead>
        <tbody>
          {polls.map((p) => (
            <tr key={p.id} onClick={() => onOpen(`${p.network}/${p.node_id}`)}>
              <td><b>{nameOf(p.network, p.node_id)}</b></td>
              <td style={{ color: NETWORKS[p.network]?.color }}>{NETWORKS[p.network]?.label}</td>
              <td>{time(p.requested_at)}</td>
              <td><PollPill state={p.state} /></td>
              <td className="small">{(p.history || []).map((h) => `${POLL_LABELS[h.state]} ${time(h.at)}`).join(" → ")}</td>
              <td className="small">{p.result ? `${fmt(p.result.temperature, 1)} °C · ${fmt(p.result.humidity, 1)} % · ${fmt(p.result.pressure, 0)} hPa · ${fmt(p.result.battery, 0)} %` : "–"}</td>
            </tr>
          ))}
          {!polls.length && <tr><td colSpan={6} className="muted">aucune interrogation</td></tr>}
        </tbody>
      </table>
    </section>
  );
}

function LogView({ rejections, feed, nameOf, onOpen }) {
  return (
    <div className="two-cols">
      <section className="card">
        <div className="card-title"><XCircle size={15} /> Messages rejetés ({rejections.length} derniers)</div>
        <p className="muted small">Plages valides : température −40…60 °C · humidité 0…100 % · pression 900…1100 hPa · batterie 0…100 %.</p>
        <table className="table">
          <thead><tr><th>Heure</th><th>Nœud</th><th>Raison</th></tr></thead>
          <tbody>
            {rejections.map((r) => (
              <tr key={r.id} onClick={() => r.node_id && onOpen(`${r.network}/${r.node_id}`)}>
                <td>{time(r.at)}</td>
                <td><b style={{ color: NETWORKS[r.network]?.color }}>{nameOf(r.network, r.node_id)}</b></td>
                <td className="small">{r.reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      <section className="card">
        <div className="card-title"><Activity size={15} /> Activité de la session</div>
        <Feed items={feed} nameOf={nameOf} onOpen={onOpen} />
      </section>
    </div>
  );
}
