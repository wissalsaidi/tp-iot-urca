// Live architecture drawn like a blueprint: nodes -> gateways -> (ChirpStack) -> broker -> platform.
// The path of a node lights up when one of its measurements arrives.
import { NETWORKS, STATE_LABELS, nodeKey, formatAge, fmt } from "./api.js";

const W = 1000, H = 310;
const X = { node: 210, gw: 450, ns: 610, broker: 760, platform: 910 };
const LANES = { thread: 66, zigbee: 160, lorawan: 254 };
const BUS_Y = LANES.zigbee;

function Box({ x, y, w = 118, h = 34, title, sub, ok = true, active }) {
  return (
    <g className={`tbox ${ok ? "" : "down"} ${active ? "active" : ""}`}>
      <rect x={x - w / 2} y={y - h / 2} width={w} height={h} rx={2} />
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
      {[["capteurs", X.node], ["passerelles", X.gw], ["serveur réseau", X.ns], ["broker mqtt", X.broker], ["plateforme", X.platform]].map(([t, x]) => (
        <g key={t}>
          <text x={x} y={14} textAnchor="middle" className="tcaption">{t}</text>
          <path d={`M${x},${20} v6`} className="ttick" />
        </g>
      ))}

      {Object.entries(LANES).map(([net, y]) => {
        const list = byNet[net];
        const nextX = net === "lorawan" ? X.ns : X.broker;
        return (
          <g key={net}>
            <text x={20} y={y + 4} className="tnet">{NETWORKS[net].label}</text>

            {list.map((n, i) => {
              const ny = y + (i - (list.length - 1) / 2) * 26;
              const k = nodeKey(n);
              const gys = net === "lorawan" ? [y - 12, y + 12] : [y];
              const temp = n.last_values?.temperature;
              return (
                <g key={k}>
                  {gys.map((gy, j) => (
                    <path key={j} d={curve(X.node + 7, ny, X.gw - 60, gy)} className={`tlink ${active(k) ? "on" : ""} ${n.state}`} />
                  ))}
                  <g className={`tnode ${n.state} ${active(k) ? "on" : ""}`} onClick={() => onOpen(k)}>
                    <title>{`${n.name} : ${STATE_LABELS[n.state]}, ${fmt(temp, 1)} °C, vu il y a ${formatAge(n.age)}`}</title>
                    <rect x={X.node - 120} y={ny - 11} width={130} height={22} className="hit" />
                    <text x={X.node - 14} y={ny + 4} textAnchor="end" className="tnode-label">
                      {n.role === "Leader" ? `${n.name} · L` : n.name}
                    </text>
                    <circle cx={X.node} cy={ny} r={5} />
                  </g>
                </g>
              );
            })}

            {net === "lorawan" ? (
              <>
                <path d={curve(X.gw + 60, y - 12, X.ns - 59, y)} className={`tlink ${netActive(net) ? "on" : ""}`} />
                <path d={curve(X.gw + 60, y + 12, X.ns - 59, y)} className={`tlink ${netActive(net) ? "on" : ""}`} />
                <Box x={X.gw} y={y - 12} h={22} title="lorawan-gw-1" ok={gwOk.lorawan} active={netActive(net)} />
                <Box x={X.gw} y={y + 12} h={22} title="lorawan-gw-2" ok={gwOk.lorawan} active={netActive(net)} />
                <path d={curve(X.ns + 59, y, X.broker - 59, BUS_Y + 14)} className={`tlink ${netActive(net) ? "on" : ""}`} />
                <Box x={X.ns} y={y} title="ChirpStack" sub="dédoublonnage" ok={gwOk.lorawan} active={netActive(net)} />
              </>
            ) : (
              <>
                <path d={curve(X.gw + 59, y, nextX - 59, BUS_Y + (net === "thread" ? -14 : 0))} className={`tlink ${netActive(net) ? "on" : ""}`} />
                <Box x={X.gw} y={y} title={net === "thread" ? "thread-br" : "zigbee-coordinator"}
                  sub={net === "thread" ? `${ROLE_FR[roles?.["thread-br"]] || "Thread"} · CoAP → MQTT` : "ZCL → MQTT"}
                  ok={gwOk[net]} active={netActive(net)} />
              </>
            )}
          </g>
        );
      })}

      <path d={curve(X.broker + 59, BUS_Y, X.platform - 59, BUS_Y)} className={`tlink ${anyActive ? "on" : ""}`} />
      <Box x={X.broker} y={BUS_Y} h={60} title="Mosquitto" sub="TLS · auth + ACL" active={anyActive} />
      <Box x={X.platform} y={BUS_Y} h={60} title="FastAPI" sub="validation · stockage" active={anyActive} />
    </svg>
  );
}
