// REST + Server-Sent Events client, shared constants and formatting helpers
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
  thread: { label: "Thread", color: "#60a5fa", desc: "IPv6 · CoAP · OpenThread", gateway: "thread-br" },
  zigbee: { label: "Zigbee", color: "#34d399", desc: "ZCL · AES-CCM · Zigbee2MQTT", gateway: "zigbee-coordinator" },
  lorawan: { label: "LoRaWAN", color: "#fb923c", desc: "Classe A · OTAA · ChirpStack", gateway: null },
};

export const METRICS = {
  temperature: { label: "Température", short: "Temp.", unit: "°C", digits: 1, color: "#f472b6" },
  humidity: { label: "Humidité", short: "Hum.", unit: "%", digits: 1, color: "#38bdf8" },
  pressure: { label: "Pression", short: "Pres.", unit: "hPa", digits: 0, color: "#a78bfa" },
  battery: { label: "Batterie", short: "Batt.", unit: "%", digits: 0, color: "#facc15" },
};

export const POLL_LABELS = {
  sent: "envoyée",
  pending: "en attente",
  success: "réussie",
  expired: "expirée",
  failed: "échec",
};

export const STATE_LABELS = { online: "En ligne", late: "En retard", lost: "Perdu" };

export const nodeKey = (n) => `${n.network}/${n.node_id}`;

export function nodeState(node, now) {
  const heard = node.last_heard || node.last_seen;
  if (!heard) return { state: "lost", age: null };
  // State from the last message heard (even rejected), not only valid measurements
  const age = (now - new Date(heard).getTime()) / 1000;
  const state = age <= node.late_after_s ? "online" : age <= node.lost_after_s ? "late" : "lost";
  return { state, age };
}

// Link quality -> 0..4 bars, whatever the network's indicator
export function signalBars(network, link) {
  if (!link) return 0;
  if (link.rssi != null && network !== "thread") {
    const r = link.rssi;
    return r >= -70 ? 4 : r >= -85 ? 3 : r >= -100 ? 2 : r >= -115 ? 1 : 0;
  }
  if (network === "zigbee" && link.lqi != null) return Math.min(4, Math.round((link.lqi / 255) * 4));
  if (network === "thread" && link.lqi != null) return Math.round((link.lqi / 3) * 4);
  if (network === "thread" && link.rssi != null) return link.rssi >= -60 ? 4 : link.rssi >= -75 ? 3 : 2;
  return 0;
}

export function linkText(network, l) {
  if (!l) return "n/d";
  const parts = [];
  if (l.rssi != null) parts.push(`${fmt(l.rssi, 0)} dBm`);
  if (l.snr != null) parts.push(`SNR ${fmt(l.snr, 1)} dB`);
  if (l.lqi != null) parts.push(network === "thread" ? `LQ ${fmt(l.lqi, 0)}/3` : `LQI ${fmt(l.lqi, 0)}`);
  if (l.gateways != null) parts.push(`${l.gateways} passerelle${l.gateways > 1 ? "s" : ""}`);
  return parts.length ? parts.join(" · ") : "n/d";
}

export function formatAge(s) {
  if (s == null) return "jamais";
  if (s < 60) return `${Math.max(0, Math.round(s))} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${String(Math.round(s % 60)).padStart(2, "0")} s`;
  return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
}

export function fmt(v, digits = 1) {
  return v == null || Number.isNaN(Number(v)) ? "–" : Number(v).toFixed(digits);
}

export const time = (t) => new Date(t).toLocaleTimeString("fr-FR");
