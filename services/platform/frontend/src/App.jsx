import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Search } from "lucide-react";
import { get, post, subscribe, NETWORKS, POLL_LABELS, STATE_LABELS, nodeKey, nodeState, fmt, time } from "./api.js";
import { PollTag } from "./widgets.jsx";
import NodeRow, { NetworkTable } from "./NodeRow.jsx";
import NodeDrawer from "./NodeDrawer.jsx";
import Topology from "./Topology.jsx";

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
const nf = new Intl.NumberFormat("fr-FR");
export default function App() {
  const now = useNow();
  // ?view=polls | log opens a tab directly (direct link, screenshots)
  const [view, setView] = useState(() => {
    const v = new URLSearchParams(window.location.search).get("view");
    return ["nodes", "polls", "log"].includes(v) ? v : "nodes";
  });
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
    setToasts((t) => [...t, { id, ...item }].slice(-3));
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 4500);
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

  // Sparkline history of every node, loaded once then fed by live events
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
          pushFeed({ kind: "bad", network: r.network, node_id: r.node_id, text: `rejeté : ${r.reason}` });
          refreshStats();
        },
        poll: (p) => {
          setPolls((list) => [p, ...list.filter((x) => x.id !== p.id)].slice(0, 50));
          const kind = p.state === "success" ? "ok" : p.state === "expired" || p.state === "failed" ? "bad" : "neutral";
          pushFeed({ kind, network: p.network, node_id: p.node_id, text: `interrogation ${POLL_LABELS[p.state]}` });
          if (p.state === "success" || p.state === "expired") {
            toast({ kind, network: p.network, node_id: p.node_id, text: `Interrogation ${POLL_LABELS[p.state]}` });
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

  // State transitions (en ligne / en retard / perdu) -> activity + notification
  const prevStates = useRef(null);
  useEffect(() => {
    if (!enriched.length) return;
    const cur = Object.fromEntries(enriched.map((n) => [nodeKey(n), n.state]));
    if (prevStates.current) {
      for (const n of enriched) {
        const before = prevStates.current[nodeKey(n)];
        if (before && before !== n.state) {
          const kind = n.state === "online" ? "ok" : n.state === "lost" ? "bad" : "warn";
          pushFeed({ kind, network: n.network, node_id: n.node_id,
            text: `${STATE_LABELS[before].toLowerCase()} → ${STATE_LABELS[n.state].toLowerCase()}` });
          if (n.state !== "late") toast({ kind, network: n.network, node_id: n.node_id, text: STATE_LABELS[n.state] });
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
  const count = (s) => enriched.filter((n) => n.state === s).length;
  const selectedNode = enriched.find((n) => nodeKey(n) === selected);
  const openPolls = polls.filter((p) => ["sent", "pending"].includes(p.state)).length;

  const doPoll = async (n) => {
    try {
      const p = await post(`/api/nodes/${n.network}/${encodeURIComponent(n.node_id)}/poll`);
      setPolls((list) => [p, ...list.filter((x) => x.id !== p.id)].slice(0, 50));
      pushFeed({ kind: "neutral", network: n.network, node_id: n.node_id, text: "interrogation envoyée" });
    } catch (e) {
      toast({ kind: "bad", network: n.network, node_id: n.node_id, text: e.message });
    }
  };

  const gateways = [
    ["thread-br", stats.gateways?.["thread-br"]],
    ["zigbee-coordinator", stats.gateways?.["zigbee-coordinator"]],
  ];

  // ------------------------------------------------------------ view
  return (
    <div className="app">
      <div className="glass-lights" aria-hidden="true" />
      <header className="topbar">
        <div className="title">
          <b>Supervision IoT</b>
          <span className="muted">Thread · Zigbee · LoRaWAN</span>
        </div>
        <nav className="tabs">
          <button className={view === "nodes" ? "active" : ""} onClick={() => setView("nodes")}>Nœuds</button>
          <button className={view === "polls" ? "active" : ""} onClick={() => setView("polls")}>
            Interrogations{openPolls ? <span className="count">{openPolls}</span> : null}
          </button>
          <button className={view === "log" ? "active" : ""} onClick={() => setView("log")}>Journal</button>
        </nav>
        <div className="conn">
          {gateways.map(([g, s]) => (
            <span key={g} className={`gw ${s === "online" ? "" : "down"}`} title={`${g} : ${s || "?"}`}>{g}</span>
          ))}
          <span className={`live ${connected ? "on" : ""}`}>{connected ? "Temps réel" : "Reconnexion…"}</span>
        </div>
      </header>

      <main className="page">
        {view === "nodes" && (
          <section className="hero">
            <div className="hero-text">
              <h1>Supervision de capteurs sur trois réseaux</h1>
              <p>Chaque mesure suit ce chemin jusqu'à la plateforme. Un nœud s'allume quand il transmet ; cliquez dessus pour son historique.</p>
            </div>
            <Topology nodes={enriched} flash={flash} now={now} gateways={stats.gateways} roles={stats.gateway_roles} onOpen={setSelected} />
          </section>
        )}

        <section className="blocks">
          {["thread", "zigbee", "lorawan"].map((k) => {
            const ns = enriched.filter((n) => n.network === k);
            const c = stats.by_network?.[k] || {};
            return (
              <button key={k} className={`block-card ${filter === k ? "active" : ""}`}
                onClick={() => { setView("nodes"); setFilter(filter === k ? "all" : k); }}>
                <span className="block-name">{NETWORKS[k].label}</span>
                <span className="block-desc">{NETWORKS[k].desc}</span>
                <span className="block-big">{ns.filter((n) => n.state === "online").length}<small>/{ns.length} en ligne</small></span>
                <span className="block-nums">
                  <span><b>{nf.format(c.received ?? 0)}</b> reçus</span>
                  <span><b>{nf.format(c.rejected ?? 0)}</b> rejetés</span>
                </span>
              </button>
            );
          })}
          <div className="block-card static">
            <span className="block-name">Plateforme</span>
            <span className="block-desc">validation · dédoublonnage · PostgreSQL</span>
            <span className="block-big">{count("online")}<small>/{enriched.length} en ligne</small></span>
            <span className="block-nums">
              <span><b>{nf.format(stats.total.received ?? 0)}</b> reçus</span>
              <span><b>{nf.format(stats.total.deduplicated ?? 0)}</b> doublons</span>
            </span>
          </div>
        </section>

        {view === "nodes" && (
          <div className="with-aside">
            <div className="main-col">
              <div className="toolbar">
                <div className="segmented">
                  {["all", ...Object.keys(NETWORKS)].map((k) => (
                    <button key={k} className={filter === k ? "active" : ""} onClick={() => setFilter(k)}>
                      {k === "all" ? "Tous" : NETWORKS[k].label}
                    </button>
                  ))}
                </div>
                <label className="search">
                  <Search size={14} />
                  <input placeholder="Rechercher" value={query} onChange={(e) => setQuery(e.target.value)} />
                </label>
              </div>

              {Object.keys(NETWORKS).filter((k) => filter === "all" || filter === k).map((k) => {
                const list = visible.filter((n) => n.network === k);
                if (!list.length) return null;
                return (
                  <NetworkTable key={k} network={k} count={list.length}>
                    {list.map((n) => (
                      <NodeRow key={nodeKey(n)} node={n} history={history[nodeKey(n)] || []} poll={lastPoll[nodeKey(n)]}
                        flash={flash[nodeKey(n)] && now - flash[nodeKey(n)] < 1000}
                        selected={selected === nodeKey(n)} onOpen={() => setSelected(nodeKey(n))} onPoll={() => doPoll(n)} />
                    ))}
                  </NetworkTable>
                );
              })}
              {!visible.length && <p className="muted empty">Aucun nœud ne correspond.</p>}
            </div>

            <aside className="aside">
              <h3>Activité</h3>
              <Feed items={feed} nameOf={nameOf} onOpen={setSelected} />
            </aside>
          </div>
        )}

        {view === "polls" && <PollsView polls={polls} nameOf={nameOf} onOpen={setSelected} />}
        {view === "log" && <LogView rejections={rejections} nameOf={nameOf} onOpen={setSelected} />}
      </main>

      {selectedNode && (
        <NodeDrawer node={selectedNode} live={liveMeasure} polls={polls} onClose={() => setSelected(null)}
          onPoll={() => doPoll(selectedNode)} />
      )}

      <div className="toasts">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.kind}`}>
            <span className="tdot" />
            <span><b>{nameOf(t.network, t.node_id)}</b> · {t.text}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

function Feed({ items, nameOf, onOpen }) {
  if (!items.length) return <p className="muted small">Rien pour l'instant. Les changements d'état, interrogations et rejets s'afficheront ici.</p>;
  return (
    <ul className="feed">
      {items.map((e) => (
        <li key={e.id} className={e.kind} onClick={() => e.node_id && onOpen(`${e.network}/${e.node_id}`)}>
          <span className="time">{time(e.at)}</span>
          <span><b>{nameOf(e.network, e.node_id)}</b> {e.text}</span>
        </li>
      ))}
    </ul>
  );
}

function PollsView({ polls, nameOf, onOpen }) {
  return (
    <section className="block">
      <h2>Interrogations</h2>
      <p className="muted small lead">
        Même requête pour les trois réseaux : <code>POST /api/nodes/&#123;réseau&#125;/&#123;id&#125;/poll</code>.
        Thread : GET CoAP. Zigbee : lecture d'attributs ZCL. LoRaWAN : message descendant livré après le prochain envoi du nœud (classe A).
      </p>
      <table className="plain">
        <thead><tr><th>Nœud</th><th>Réseau</th><th>Demandée</th><th>État</th><th>Déroulement</th><th>Résultat</th></tr></thead>
        <tbody>
          {polls.map((p) => (
            <tr key={p.id} onClick={() => onOpen(`${p.network}/${p.node_id}`)}>
              <td className="nname">{nameOf(p.network, p.node_id)}</td>
              <td><span className="ndot" style={{ background: NETWORKS[p.network]?.color }} />{NETWORKS[p.network]?.label}</td>
              <td className="num">{time(p.requested_at)}</td>
              <td><PollTag state={p.state} /></td>
              <td className="muted small">{(p.history || []).map((h) => `${POLL_LABELS[h.state]} ${time(h.at)}`).join("  →  ")}</td>
              <td className="small">{p.result ? `${fmt(p.result.temperature, 1)} °C, ${fmt(p.result.humidity, 1)} %, ${fmt(p.result.pressure, 0)} hPa, ${fmt(p.result.battery, 0)} %` : "–"}</td>
            </tr>
          ))}
          {!polls.length && <tr><td colSpan={6} className="muted">Aucune interrogation.</td></tr>}
        </tbody>
      </table>
    </section>
  );
}

function LogView({ rejections, nameOf, onOpen }) {
  return (
    <section className="block">
      <h2>Messages rejetés</h2>
      <p className="muted small lead">Plages valides : température −40 à 60 °C, humidité 0 à 100 %, pression 900 à 1100 hPa, batterie 0 à 100 %.</p>
      <table className="plain">
        <thead><tr><th>Heure</th><th>Nœud</th><th>Réseau</th><th>Raison</th></tr></thead>
        <tbody>
          {rejections.map((r) => (
            <tr key={r.id} onClick={() => r.node_id && onOpen(`${r.network}/${r.node_id}`)}>
              <td className="num">{time(r.at)}</td>
              <td className="nname">{nameOf(r.network, r.node_id)}</td>
              <td><span className="ndot" style={{ background: NETWORKS[r.network]?.color }} />{NETWORKS[r.network]?.label}</td>
              <td className="small">{r.reason}</td>
            </tr>
          ))}
          {!rejections.length && <tr><td colSpan={4} className="muted">Aucun rejet.</td></tr>}
        </tbody>
      </table>
    </section>
  );
}
