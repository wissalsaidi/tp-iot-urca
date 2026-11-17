// Live architecture diagram: nodes -> gateways -> (ChirpStack) -> broker -> platform.
// The path of a node lights up when one of its measurements arrives.
import { NETWORKS, STATE_LABELS, nodeKey, formatAge } from "./api.js";

const W = 1000, H = 300;
const X = { node: 200, gw: 450, ns: 610, broker: 760, platform: 910 };
const LANES = { thread: 58, zigbee: 150, lorawan: 242 };

function Box({ x, y, w = 118, h = 34, title, sub, ok = true, active }) {
  return (
    <g className={`tbox ${ok ? "" : "down"} ${active ? "active" : ""}`}>
      <rect x={x - w / 2} y={y - h / 2} width={w} height={h} rx={8} />
      <text x={x} y={sub ? y - 3 : y + 4} textAnchor="middle" className="tbox-title">{title}</text>
      {sub && <text x={x} y={y + 11} textAnchor="middle" className="tbox-sub">{sub}</text>}
    </g>
  );
}

const curve = (x1, y1, x2, y2) => {
  const mx = (x1 + x2) / 2;
  return `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}`;
};

const ROLE_FR = { leader: "Leader", router: "Router", child: "Enfant" };

export default function Topology({ nodes, flash, now, gateways, roles, onOpen }) {
  const active = (k) => flash[k] && now - flash[k] < 1500;
  const byNet = Object.fromEntries(Object.keys(LANES).map((n) => [n, nodes.filter((x) => x.network === n)]));
  const netActive = (n) => byNet[n].some((x) => active(nodeKey(x)));
  const gwOk = {
    thread: gateways?.["thread-br"] === "online",
    zigbee: gateways?.["zigbee-coordinator"] === "online",
    lorawan: byNet.lorawan.some((n) => n.state === "online"),
  };
  const anyActive = Object.keys(LANES).some(netActive);

  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="topology" role="img" aria-label="Architecture en direct">
      {/* column captions */}
      {[["Capteurs", X.node], ["Passerelles", X.gw], ["Serveur réseau", X.ns], ["Broker MQTT", X.broker], ["Plateforme", X.platform]].map(([t, x]) => (
        <text key={t} x={x} y={14} textAnchor="middle" className="tcaption">{t}</text>
      ))}

      {Object.entries(LANES).map(([net, y]) => {
        const list = byNet[net];
        const gwX = X.gw;
        const nextX = net === "lorawan" ? X.ns : X.broker;
        return (
          <g key={net}>
            <text x={18} y={y + 4} className="tnet" style={{ fill: NETWORKS[net].color }}>{NETWORKS[net].label}</text>

            {/* node -> gateway links */}
            {list.map((n, i) => {
              const ny = y + (i - (list.length - 1) / 2) * 26;
              const k = nodeKey(n);
              const gys = net === "lorawan" ? [y - 12, y + 12] : [y];
              return (
                <g key={k}>
                  {gys.map((gy, j) => (
                    <path key={j} d={curve(X.node + 8, ny, gwX - 60, gy)} className={`tlink ${active(k) ? "on" : ""} ${n.state}`} />
                  ))}
                  <g className={`tnode ${n.state} ${active(k) ? "on" : ""}`} onClick={() => onOpen(k)}>
                    <title>{`${n.name} : ${STATE_LABELS[n.state]}, vu il y a ${formatAge(n.age)}`}</title>
                    <text x={X.node - 14} y={ny + 4} textAnchor="end" className="tnode-label">
                      {n.role === "Leader" ? `${n.name} · Leader` : n.name}
                    </text>
                    <circle cx={X.node} cy={ny} r={7} />
                  </g>
                </g>
              );
            })}

            {/* gateway(s) -> next hop */}
            {net === "lorawan" ? (
              <>
                <path d={curve(gwX + 60, y - 12, X.ns - 59, y)} className={`tlink ${netActive(net) ? "on" : ""}`} />
                <path d={curve(gwX + 60, y + 12, X.ns - 59, y)} className={`tlink ${netActive(net) ? "on" : ""}`} />
                <Box x={gwX} y={y - 12} h={22} title="lorawan-gw-1" ok={gwOk.lorawan} active={netActive(net)} />
                <Box x={gwX} y={y + 12} h={22} title="lorawan-gw-2" ok={gwOk.lorawan} active={netActive(net)} />
                <path d={curve(X.ns + 59, y, X.broker - 59, LANES.zigbee + 14)} className={`tlink ${netActive(net) ? "on" : ""}`} />
                <Box x={X.ns} y={y} title="ChirpStack" sub="dédoublonnage" ok={gwOk.lorawan} active={netActive(net)} />
              </>
            ) : (
              <>
                <path d={curve(gwX + 59, y, nextX - 59, LANES.zigbee + (net === "thread" ? -14 : 0))} className={`tlink ${netActive(net) ? "on" : ""}`} />
                <Box x={gwX} y={y} title={net === "thread" ? "thread-br" : "zigbee-coordinator"}
                  sub={net === "thread" ? `${ROLE_FR[roles?.["thread-br"]] || "Thread"} · CoAP → MQTT` : "ZCL → MQTT"}
                  ok={gwOk[net]} active={netActive(net)} />
              </>
            )}
          </g>
        );
      })}

      <path d={curve(X.broker + 59, LANES.zigbee, X.platform - 59, LANES.zigbee)} className={`tlink ${anyActive ? "on" : ""}`} />
      <Box x={X.broker} y={LANES.zigbee} h={60} title="Mosquitto" sub="auth + ACL" active={anyActive} />
      <Box x={X.platform} y={LANES.zigbee} h={60} title="FastAPI" sub="validation · stockage" active={anyActive} />
    </svg>
  );
}
