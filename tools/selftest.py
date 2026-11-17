"""End-to-end self test of the simulated networks, through the MQTT broker only.

Run with:  docker compose --profile test run --rm selftest

Checks, for Thread and Zigbee:
  1. the gateway is online (retained status topic)
  2. every expected node publishes measurements
  3. a poll (CoAP GET / ZCL Read Attributes) reaches "success" on every node
     (or "pending" then "success" for sleepy nodes)
"""

import json
import os
import sys
import threading
import time
import uuid

import paho.mqtt.client as mqtt

THREAD_NODES = {"thread-router-1", "thread-med-1", "thread-sed-1"}
ZIGBEE_NODES = {"zigbee-router-1", "zigbee-sed-1", "zigbee-sed-2"}
# Sleeps 55 s, longer than the 25 s read timeout: "pending -> expired" is the
# expected answer when the read starts just after it fell asleep.
MAY_EXPIRE = {"zigbee-sed-2"}
LISTEN_S = float(os.environ.get("LISTEN_S", "75"))
POLL_TIMEOUT_S = float(os.environ.get("POLL_TIMEOUT_S", "70"))

lock = threading.Lock()
seen = {"thread": {}, "zigbee": {}}  # name -> count of measurements
invalid = {"thread": 0, "zigbee": 0}
gateways = {}
thread_ids = {}  # eui64 -> name
polls = {}  # request id -> list of states
RANGES = {"temperature": (-40, 60), "humidity": (0, 100), "pressure": (900, 1100), "battery": (0, 100)}


def out_of_range(m: dict) -> bool:
    return any(k in m and m[k] is not None and not (lo <= m[k] <= hi) for k, (lo, hi) in RANGES.items())


def on_connect(c, u, f, rc, p):
    c.subscribe([("iot/thread/#", 1), ("zigbee2mqtt/#", 1), ("status/#", 1)])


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
        elif t.startswith("zigbee2mqtt/") and t.count("/") == 1 and "bridge" not in t:
            name = t.split("/")[1]
            seen["zigbee"][name] = seen["zigbee"].get(name, 0) + 1
            invalid["zigbee"] += out_of_range(data)


def main() -> int:
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"selftest-{uuid.uuid4().hex[:6]}")
    with open("/secrets/mqtt_platform.pw") as f:
        c.username_pw_set("platform", f.read().strip())
    c.on_connect, c.on_message = on_connect, on_message
    c.connect("mosquitto", 1883, 30)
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

    deadline = time.time() + max(LISTEN_S, POLL_TIMEOUT_S)
    while time.time() < deadline:
        with lock:
            done = all(polls.get(r, [""])[-1] in ("success", "expired", "failed") for r in requests)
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
    for net, expected in (("thread", THREAD_NODES), ("zigbee", ZIGBEE_NODES)):
        for name in sorted(expected):
            n = seen[net].get(name, 0)
            ok &= n > 0
            print(f"  {'OK ' if n else 'BAD'} {name:18} {n} message(s)")
        print(f"      {net}: {invalid[net]} message(s) with an out-of-range value (to be rejected by the platform)")

    print("== RESULT:", "ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
