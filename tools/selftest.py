"""End-to-end self test of the simulated networks, through the MQTT broker only.

Run with:  docker compose --profile test run --rm selftest

Checks, for Thread, Zigbee and LoRaWAN:
  1. the Thread / Zigbee gateways are online (retained status topic)
  2. every expected node publishes measurements
  3. a poll reaches "success" on every node: CoAP GET (Thread), ZCL Read
     Attributes (Zigbee), class A downlink answered by the next uplinks (LoRaWAN)
"""

import base64
import json
import os
import random
import ssl
import struct
import sys
import threading
import time
import uuid

import paho.mqtt.client as mqtt

THREAD_NODES = {"thread-router-1", "thread-med-1", "thread-sed-1"}
ZIGBEE_NODES = {"zigbee-router-1", "zigbee-sed-1", "zigbee-sed-2"}
# Polls its parent once a minute: a read is kept 4 x 7.68 s by the parent, so
# "pending -> expired" is a correct answer when the device does not wake up in time.
MAY_EXPIRE = {"zigbee-sed-2"}
LORAWAN_NODES = {"lorawan-node-1", "lorawan-node-2", "lorawan-node-3"}
LISTEN_S = float(os.environ.get("LISTEN_S", "75"))
POLL_TIMEOUT_S = float(os.environ.get("POLL_TIMEOUT_S", "150"))  # LoRaWAN class A: next uplink

lock = threading.Lock()
seen = {"thread": {}, "zigbee": {}, "lorawan": {}}  # name -> count of measurements
invalid = {"thread": 0, "zigbee": 0, "lorawan": 0}
lora_tokens = {}  # token -> request id
lora_dev = {}  # dev_eui -> request id
gateways = {}
thread_ids = {}  # eui64 -> name
polls = {}  # request id -> list of states
RANGES = {"temperature": (-40, 60), "humidity": (0, 100), "pressure": (900, 1100), "battery": (0, 100)}


def out_of_range(m: dict) -> bool:
    return any(k in m and m[k] is not None and not (lo <= m[k] <= hi) for k, (lo, hi) in RANGES.items())


def on_connect(c, u, f, rc, p):
    c.subscribe([("iot/thread/#", 1), ("zigbee2mqtt/#", 1), ("status/#", 1),
                 ("application/+/device/+/event/up", 1), ("application/+/device/+/event/txack", 1)])


def on_message(c, u, msg):
    t = msg.topic
    try:
        data = json.loads(msg.payload)
    except ValueError:
        return
    with lock:
        if t.startswith("status/gateway/"):
            gateways[t.split("/")[-1]] = data.get("state")
        elif t == "zigbee2mqtt/bridge/state":
            gateways["zigbee-coordinator"] = data.get("state")
        elif t.startswith("iot/thread/") and t.endswith("/info"):
            thread_ids[data["node_id"]] = data.get("name")
        elif t.startswith("iot/thread/") and t.endswith("/telemetry"):
            seen["thread"][data.get("name")] = seen["thread"].get(data.get("name"), 0) + 1
            invalid["thread"] += out_of_range(data["measurements"])
        elif t.startswith("iot/thread/") and t.endswith("/poll/status"):
            polls.setdefault(data["request_id"], []).append(data["state"])
        elif t.startswith("zigbee2mqtt/") and t.endswith("/get/status"):
            polls.setdefault(data["transaction"], []).append(data["state"])
        elif t.startswith("application/") and t.endswith("/event/txack"):
            rid = lora_dev.get(data["deviceInfo"]["devEui"])
            if rid and polls[rid][-1] == "sent":
                polls[rid].append("pending")  # downlink sent in RX1/RX2, waiting for the answer
        elif t.startswith("application/") and t.endswith("/event/up"):
            name = data["deviceInfo"]["deviceName"]
            obj = data.get("object") or {}
            seen["lorawan"][name] = seen["lorawan"].get(name, 0) + 1
            invalid["lorawan"] += out_of_range(obj)
            rid = lora_tokens.get(int(obj.get("poll_token", -1)))
            if rid:
                polls[rid].append("success")
        elif t.startswith("zigbee2mqtt/") and t.count("/") == 1 and "bridge" not in t:
            name = t.split("/")[1]
            seen["zigbee"][name] = seen["zigbee"].get(name, 0) + 1
            invalid["zigbee"] += out_of_range(data)


def main() -> int:
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"selftest-{uuid.uuid4().hex[:6]}")
    with open("/secrets/mqtt_platform.pw") as f:
        c.username_pw_set("platform", f.read().strip())
    c.tls_set(ca_certs="/secrets/mqtt_ca.crt", tls_version=ssl.PROTOCOL_TLS_CLIENT)
    c.on_connect, c.on_message = on_connect, on_message
    c.connect("mosquitto", 8883, 30)
    c.loop_start()
    time.sleep(3)

    print("== Polls")
    requests = {}
    with lock:
        ids = dict(thread_ids)
    for eui, name in ids.items():
        rid = f"selftest-{name}-{uuid.uuid4().hex[:4]}"
        requests[rid] = name
        c.publish(f"cmd/thread/{eui}/poll", json.dumps({"request_id": rid}), qos=1)
    for name in sorted(ZIGBEE_NODES):
        rid = f"selftest-{name}-{uuid.uuid4().hex[:4]}"
        requests[rid] = name
        c.publish(f"zigbee2mqtt/{name}/get", json.dumps({"transaction": rid}), qos=1)
    with open("/secrets/lorawan_application_id") as f:
        app_id = f.read().strip()
    for name in sorted(LORAWAN_NODES):
        with open(f"/secrets/{name}.keys") as f:
            dev_eui = f.read().strip()[:16]
        token = random.randint(1, 0xFFFF)
        rid = f"selftest-{name}-{token}"
        with lock:
            requests[rid], lora_tokens[token], lora_dev[dev_eui] = name, rid, rid
            polls[rid] = ["sent"]
        down = {"devEui": dev_eui, "confirmed": False, "fPort": 10,
                "data": base64.b64encode(bytes([1]) + struct.pack(">H", token)).decode()}
        c.publish(f"application/{app_id}/device/{dev_eui}/command/down", json.dumps(down), qos=1)

    deadline = time.time() + max(LISTEN_S, POLL_TIMEOUT_S)
    while time.time() < deadline:
        with lock:
            done = all(polls.get(r, [""])[-1] in ("success", "expired", "failed") for r in requests)
            done = done and all(seen["lorawan"].get(n) for n in LORAWAN_NODES)
        if done and time.time() > deadline - (max(LISTEN_S, POLL_TIMEOUT_S) - LISTEN_S):
            break
        time.sleep(1)
    c.loop_stop()

    ok = True
    for rid, name in sorted(requests.items(), key=lambda x: x[1]):
        states = polls.get(rid, [])
        good = bool(states) and states[-1] == "success"
        expected_expiry = name in MAY_EXPIRE and states[-2:] == ["pending", "expired"]
        ok &= good or expected_expiry
        note = "  (expected: asleep longer than the timeout)" if expected_expiry else ""
        print(f"  {'OK ' if good or expected_expiry else 'BAD'} {name:18} {' -> '.join(states) or 'no answer'}{note}")

    print("== Gateways")
    for gw in ("thread-br", "zigbee-coordinator"):
        state = gateways.get(gw)
        ok &= state == "online"
        print(f"  {'OK ' if state == 'online' else 'BAD'} {gw:18} {state}")

    print(f"== Measurements received in {LISTEN_S:.0f}+ s")
    for net, expected in (("thread", THREAD_NODES), ("zigbee", ZIGBEE_NODES), ("lorawan", LORAWAN_NODES)):
        for name in sorted(expected):
            n = seen[net].get(name, 0)
            ok &= n > 0
            print(f"  {'OK ' if n else 'BAD'} {name:18} {n} message(s)")
        print(f"      {net}: {invalid[net]} message(s) with an out-of-range value (to be rejected by the platform)")

    print("== RESULT:", "ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
