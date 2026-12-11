"""MQTT ingestion: adapters for the three networks -> common data model.

Pipeline for every measurement message:
  received (counted) -> adapter (network format -> common model)
  -> validation (types, identifiers, physical ranges): rejected = logged + counted
  -> duplicate check (same node + same dedup key recently): deduplicated = counted
  -> stored with its timestamp -> pushed to the dashboard (SSE)
"""

import json
import logging
import math
import os
import re
import ssl
import threading
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

log = logging.getLogger("ingest")

# Valid ranges from the subject
RANGES = {
    "temperature": (-40.0, 60.0),
    "humidity": (0.0, 100.0),
    "pressure": (900.0, 1100.0),
    "battery": (0.0, 100.0),
}
ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,64}$")
NAME_RE = re.compile(r"^[A-Za-z0-9 :._-]{1,64}$")

SUBSCRIPTIONS = [
    ("iot/thread/+/telemetry", 1),
    ("iot/thread/+/info", 1),
    ("iot/thread/+/poll/status", 1),
    ("status/gateway/+", 1),
    ("zigbee2mqtt/+", 1),
    ("zigbee2mqtt/bridge/devices", 1),
    ("zigbee2mqtt/bridge/state", 1),
    ("zigbee2mqtt/+/get/status", 1),
    ("application/+/device/+/event/up", 1),
    ("application/+/device/+/event/join", 1),
    ("application/+/device/+/event/txack", 1),
    ("application/+/device/+/event/log", 1),
]


class Rejected(Exception):
    pass


def parse_ts(value) -> datetime:
    """Timestamp source: gateway / network server reception time, else now."""
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def number(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise Rejected(f"{name}: missing or not a number ({value!r})")
    return float(value)


def validate(m: dict) -> dict:
    if not ID_RE.match(str(m.get("node_id", ""))):
        raise Rejected(f"invalid node identifier {m.get('node_id')!r}")
    if m.get("name") is not None and not NAME_RE.match(str(m["name"])):
        raise Rejected(f"invalid node name {m['name']!r}")
    for key, (lo, hi) in RANGES.items():
        v = number(key, m.get(key))
        if not lo <= v <= hi:
            raise Rejected(f"{key} out of range: {v:g} not in [{lo:g}, {hi:g}]")
        m[key] = v
    for key in ("rssi", "snr", "lqi"):
        if m.get(key) is not None:
            m[key] = number(key, m[key])
    return m


class Ingest:
    def __init__(self, db, publish_event, polls):
        self.db = db
        self.emit = publish_event  # callable(event_type, data), thread safe
        self.polls = polls
        self.lock = threading.Lock()
        self.gateways = {}
        self.gateway_roles = {}  # e.g. thread-br -> router / leader
        self.client = None

    # ---------------------------------------------------------------- MQTT
    def start(self):
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="platform-ingest",
                        clean_session=False)  # persistent session: nothing lost while we restart
        c.username_pw_set("platform", open(os.environ["MQTT_PASSWORD_FILE"]).read().strip())
        # TLS: the broker certificate is checked against the private CA (name "mosquitto")
        c.tls_set(ca_certs=os.environ.get("MQTT_CA_FILE", "/secrets/mqtt_ca.crt"), tls_version=ssl.PROTOCOL_TLS_CLIENT)
        c.reconnect_delay_set(1, 30)
        c.on_connect = self.on_connect
        c.on_message = self.on_message
        c.connect_async(os.environ.get("MQTT_HOST", "mosquitto"), int(os.environ.get("MQTT_PORT", "8883")), 30)
        c.loop_start()
        self.client = c

    def on_connect(self, client, userdata, flags, reason, props):
        log.info("MQTT connected over TLS (%s)", reason)
        client.subscribe(SUBSCRIPTIONS)

    def publish(self, topic, payload: dict):
        self.client.publish(topic, json.dumps(payload), qos=1)

    def on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            self._reject("unknown", None, "payload is not JSON", msg.payload[:200].decode(errors="replace"))
            return
        try:
            with self.lock:
                self.route(msg.topic, data)
        except Exception:  # never let one bad message kill the consumer
            log.exception("error while handling %s", msg.topic)

    def route(self, topic: str, data):
        t = topic.split("/")
        if t[0] == "iot" and t[1] == "thread":
            if t[3] == "telemetry":
                self.measurement("thread", data, self.from_thread)
            elif t[3] == "info":
                # role left untouched: the live Thread role comes with each measurement
                self.db.upsert_node("thread", t[2], data.get("name"), None,
                                    {"ml_eid": data.get("ml_eid")})
                self.emit("nodes", None)
            elif t[3] == "poll":
                self.polls.on_gateway_status("thread", data.get("request_id"), data.get("state"), data)
        elif t[0] == "status" and t[1] == "gateway":
            self.polls.on_gateway_state(t[2], self.gateways.get(t[2]), data.get("state"))
            self.gateways[t[2]] = data.get("state")
            if data.get("thread_role"):
                self.gateway_roles[t[2]] = data["thread_role"]
            self.emit("gateways", self.gateways)
        elif t[0] == "zigbee2mqtt":
            if t[1] == "bridge":
                if len(t) == 3 and t[2] == "devices":
                    self.zigbee_devices(data)
                elif len(t) == 3 and t[2] == "state":
                    self.polls.on_gateway_state("zigbee-coordinator", self.gateways.get("zigbee-coordinator"),
                                                data.get("state"))
                    self.gateways["zigbee-coordinator"] = data.get("state")
                    self.emit("gateways", self.gateways)
            elif len(t) == 2:
                self.measurement("zigbee", data, lambda d: self.from_zigbee(t[1], d))
            elif len(t) == 4 and t[2] == "get" and t[3] == "status":
                self.polls.on_gateway_status("zigbee", data.get("transaction"), data.get("state"), data)
        elif t[0] == "application" and t[2] == "device":
            event = t[5]
            if event == "up":
                self.measurement("lorawan", data, lambda d: self.from_lorawan(t[1], d))
            elif event == "join":
                info = data.get("deviceInfo", {})
                self.db.upsert_node("lorawan", info.get("devEui"), info.get("deviceName"), "classA",
                                    {"dev_addr": data.get("devAddr"), "application_id": t[1]})
                self.emit("nodes", None)
            elif event == "txack":
                self.polls.on_lorawan_txack(data.get("deviceInfo", {}).get("devEui"))
            elif event == "log" and data.get("level") in ("WARNING", "ERROR"):
                # Frames rejected by the network server itself (replay, bad MIC...)
                dev = str(data.get("deviceInfo", {}).get("devEui", "")).lower() or None
                ctx = data.get("context") or {}
                fcnt = f", FCnt {ctx['f_cnt_up']}" if "f_cnt_up" in ctx else ""
                self._reject("lorawan", dev, f"rejeté par ChirpStack ({data.get('code')}{fcnt}) : "
                             f"{data.get('description')}", data)

    # ------------------------------------------------------------ adapters
    def from_thread(self, d: dict) -> dict:
        m = d.get("measurements") or {}
        meta = d.get("meta") or {}
        # Live Thread role (dynamic: a router may become Leader), with the device type
        kind = meta.get("role")
        role = {"leader": "Leader", "router": "Router",
                "child": f"Enfant {kind.upper()}" if kind in ("med", "sed") else "Enfant"}.get(meta.get("thread_state"), kind)
        return {
            "network": "thread", "node_id": str(d.get("node_id", "")).lower(), "name": d.get("name"),
            "role": role, "ts": parse_ts(d.get("ts_gateway")),
            **{k: m.get(k) for k in RANGES},
            "rssi": (d.get("link") or {}).get("rssi_dbm"), "snr": None,
            "lqi": (d.get("link") or {}).get("link_quality"),  # Thread link quality 0-3 (end devices)
            "gateways": None,
            "source": d.get("source", "push"),
            "dedup_key": f"seq:{d.get('seq')}",  # node sequence number
            "meta": {"ml_eid": (d.get("meta") or {}).get("ml_eid")},
        }

    def from_zigbee(self, name: str, d: dict) -> dict:
        dev = d.get("device") or {}
        return {
            "network": "zigbee", "node_id": str(dev.get("ieee_address", "")).lower(), "name": name,
            "role": dev.get("type"), "ts": parse_ts(d.get("last_seen")),
            **{k: d.get(k) for k in RANGES},
            "rssi": None, "snr": None, "lqi": d.get("linkquality"), "gateways": None,
            "source": "poll" if d.get("source") == "read" else "push",
            "dedup_key": f"fc:{d.get('frame_counter')}",  # NWK security frame counter
            "meta": {"network_address": dev.get("network_address")},
        }

    def from_lorawan(self, app_id: str, d: dict) -> dict:
        info = d.get("deviceInfo") or {}
        obj = d.get("object") or {}
        rx = d.get("rxInfo") or []
        best = max(rx, key=lambda r: r.get("rssi", -999)) if rx else {}
        m = {
            "network": "lorawan", "node_id": str(info.get("devEui", "")).lower(), "name": info.get("deviceName"),
            "role": "classA", "ts": parse_ts(d.get("time")),
            **{k: obj.get(k) for k in RANGES},
            "rssi": best.get("rssi"), "snr": best.get("snr"), "lqi": None, "gateways": len(rx),
            "source": "poll" if d.get("fPort") == 3 else "push",
            "dedup_key": f"fcnt:{d.get('devAddr')}:{d.get('fCnt')}",
            "meta": {"dev_addr": d.get("devAddr"), "application_id": app_id,
                     "gateways_seen": sorted({r.get("gatewayId") for r in rx})},
        }
        if d.get("fPort") == 3 and "poll_token" in obj:
            m["poll_token"] = int(obj["poll_token"])
        return m

    def zigbee_devices(self, devices):
        for dev in devices if isinstance(devices, list) else []:
            self.db.upsert_node("zigbee", str(dev.get("ieee_address", "")).lower(), dev.get("friendly_name"),
                                dev.get("type"), {"network_address": dev.get("network_address"),
                                                  "sleepy": dev.get("sleepy"), "model": dev.get("model_id")})
        self.emit("nodes", None)

    # ------------------------------------------------------------ pipeline
    def measurement(self, network: str, raw: dict, adapter):
        self.db.incr(network, "received")
        node_id = None
        try:
            m = adapter(raw)
            node_id = m.get("node_id")
            validate(m)
        except Rejected as exc:
            if node_id and ID_RE.match(str(node_id)):
                self.db.touch(network, node_id)  # invalid data, but the node is alive
            self._reject(network, node_id, str(exc), raw)
            return
        except (TypeError, KeyError, ValueError, AttributeError) as exc:
            self._reject(network, node_id, f"malformed message: {exc}", raw)
            return

        self.db.upsert_node(network, m["node_id"], m.get("name"), m.get("role"), m.get("meta"))
        self.db.touch(network, m["node_id"])
        if m.get("poll_token") is not None:
            self.polls.on_lorawan_answer(m["node_id"], m["poll_token"], m)

        if self.db.is_duplicate(network, m["node_id"], m["dedup_key"]):
            self.db.incr(network, "deduplicated")
            log.info("duplicate dropped: %s %s %s", network, m["node_id"], m["dedup_key"])
            self.emit("stats", None)
            return
        row = self.db.insert_measurement(m)
        self.emit("measurement", {
            "network": network, "node_id": m["node_id"], "ts": row["ts"].isoformat(),
            "source": m["source"], **{k: m[k] for k in RANGES},
            "rssi": m.get("rssi"), "snr": m.get("snr"), "lqi": m.get("lqi"), "gateways": m.get("gateways"),
        })

    def _reject(self, network, node_id, reason, payload):
        self.db.incr(network, "rejected")
        self.db.reject(network, node_id, reason, payload)
        log.warning("REJECTED %s %s: %s", network, node_id, reason)
        self.emit("rejection", {"network": network, "node_id": node_id, "reason": reason,
                                "at": datetime.now(timezone.utc).isoformat()})
