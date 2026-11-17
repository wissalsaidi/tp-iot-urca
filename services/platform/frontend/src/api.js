// REST + Server-Sent Events client
export async function get(path) {
  const r = await fetch(path);
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}

export async function post(path) {
  const r = await fetch(path, { method: "POST" });
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}

// EventSource reconnects by itself (retry sent by the server).
export function subscribe(handlers, onStatus) {
  const es = new EventSource("/api/events");
  es.onopen = () => onStatus(true);
  es.onerror = () => onStatus(false);
  for (const [type, fn] of Object.entries(handlers)) {
    es.addEventListener(type, (e) => fn(JSON.parse(e.data)));
  }
  return () => es.close();
}

export const NETWORKS = {
  thread: { label: "Thread", color: "#3b82f6" },
  zigbee: { label: "Zigbee", color: "#16a34a" },
  lorawan: { label: "LoRaWAN", color: "#ea580c" },
};

export const METRICS = {
  temperature: { label: "Température", unit: "°C", digits: 1 },
  humidity: { label: "Humidité", unit: "%", digits: 1 },
  pressure: { label: "Pression", unit: "hPa", digits: 0 },
  battery: { label: "Batterie", unit: "%", digits: 0 },
};

export const POLL_LABELS = {
  sent: "envoyée",
  pending: "en attente",
  success: "réussie",
  expired: "expirée",
  failed: "échec",
};

export const STATE_LABELS = { online: "en ligne", late: "en retard", lost: "perdu" };

export function nodeState(node, now) {
  if (!node.last_seen) return { state: "lost", age: null };
  const age = (now - new Date(node.last_seen).getTime()) / 1000;
  const state = age <= node.late_after_s ? "online" : age <= node.lost_after_s ? "late" : "lost";
  return { state, age };
}

export function formatAge(s) {
  if (s == null) return "jamais";
  if (s < 60) return `${Math.max(0, Math.round(s))} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
  return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
}

export function fmt(v, digits = 1) {
  return v == null ? "–" : Number(v).toFixed(digits);
}
