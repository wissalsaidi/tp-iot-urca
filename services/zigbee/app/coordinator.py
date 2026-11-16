"""Simulated Zigbee coordinator + Zigbee2MQTT-style bridge.

* Forms the network, accepts Join Requests and assigns 16-bit NWK addresses
  (the IEEE -> NWK table is persisted).
* Checks the NWK frame counter of every device: replays/duplicates are dropped.
* Translates ZCL attribute reports into MQTT, Zigbee2MQTT format:
    zigbee2mqtt/<friendly_name>            device state (JSON)
    zigbee2mqtt/<friendly_name>/get        read request   {"transaction": "<id>"}
    zigbee2mqtt/<friendly_name>/get/status read progress  sent/pending/success/expired
    zigbee2mqtt/bridge/devices             device list with clusters (retained)
    zigbee2mqtt/bridge/state               online/offline (retained, LWT)
"""

import asyncio
import json
import logging
import os
import random
import struct
import time
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

import zigbee as zb

RADIO_IF = os.environ["RADIO_IF"]
READ_TIMEOUT = float(os.environ.get("ZIGBEE_READ_TIMEOUT", "25"))
READ_RETRY = 2.0
STATE_FILE = "/data/coordinator.json"
BASE = "zigbee2mqtt"

logging.basicConfig(level="INFO", format="%(asctime)s zigbee-coordinator %(levelname)s: %(message)s")
log = logging.getLogger("coordinator")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Coordinator:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.ieee = bytes.fromhex("00124b0000000001")
        self.sec = zb.Security(zb.read_secret("/secrets/zigbee_network_key"))
        self.radio = zb.Radio(RADIO_IF, self.sec, self.ieee)
        saved = zb.load_json(STATE_FILE, {"devices": {}, "counter": 0})
        self.devices: dict[str, dict] = saved["devices"]  # key: "0x<ieee>"
        self.counter = saved["counter"] + 1000  # skip values possibly used before a crash
        self.zcl_seq = 0
        self.pending_reads: dict[tuple[str, int], asyncio.Future] = {}
        self.read_queues: dict[str, asyncio.Queue] = {}
        self.publish_tasks: dict[str, asyncio.TimerHandle] = {}
        self.stats = {"replayed": 0}
        self.mqtt = None
        self._save()

    def _save(self):
        zb.save_json(STATE_FILE, {"devices": self.devices, "counter": self.counter})

    # ------------------------------------------------------------- MQTT
    def start_mqtt(self):
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="zigbee-coordinator", clean_session=False)
        c.username_pw_set(os.environ["MQTT_USER"], zb.read_secret(os.environ["MQTT_PASSWORD_FILE"]))
        c.will_set(f"{BASE}/bridge/state", json.dumps({"state": "offline"}), qos=1, retain=True)
        c.reconnect_delay_set(1, 30)

        def on_connect(client, userdata, flags, reason, props):
            log.info("MQTT connected (%s)", reason)
            client.publish(f"{BASE}/bridge/state", json.dumps({"state": "online"}), qos=1, retain=True)
            client.subscribe(f"{BASE}/+/get", qos=1)
            self.loop.call_soon_threadsafe(self.publish_devices)

        def on_message(client, userdata, msg):
            name = msg.topic.split("/")[1]
            try:
                body = json.loads(msg.payload or b"{}")
                transaction = str(body.get("transaction") or body.get("request_id") or "")
            except (ValueError, AttributeError):
                log.warning("bad read request on %s", msg.topic)
                return
            self.loop.call_soon_threadsafe(self.enqueue_read, name, transaction)

        c.on_connect, c.on_message = on_connect, on_message
        c.connect_async(os.environ.get("MQTT_HOST", "mosquitto"), int(os.environ.get("MQTT_PORT", "1883")), 30)
        c.loop_start()
        self.mqtt = c

    def publish(self, topic: str, payload, retain=False):
        if self.mqtt:
            self.mqtt.publish(topic, json.dumps(payload), qos=1, retain=retain)

    def publish_devices(self):
        devices = [
            {
                "ieee_address": ieee,
                "network_address": d["nwk"],
                "friendly_name": d["name"],
                "type": d["type"],
                "power_source": "Mains (single phase)" if d["type"] == "Router" else "Battery",
                "sleepy": d["sleepy"],
                "model_id": d["model"],
                "endpoints": {
                    "1": {
                        "profile_id": zb.PROFILE_HA,
                        "clusters": {
                            "input": ["genBasic"] + [zb.CLUSTER_NAMES[m.cluster] for m in zb.MEASURES],
                            "output": [],
                        },
                    }
                },
            }
            for ieee, d in self.devices.items()
        ]
        self.publish(f"{BASE}/bridge/devices", devices, retain=True)

    # -------------------------------------------------------- radio side
    def send(self, dst: int, payload: bytes, ftype=zb.FT_DATA):
        self.counter += 1
        if self.counter % 100 == 0:
            self._save()
        self.radio.send(zb.Frame(ftype, dst, zb.NWK_COORDINATOR, self.ieee, self.counter, payload))

    def check_counter(self, f: zb.Frame) -> bool:
        d = self.devices.get(f.ieee_hex)
        if d is None:
            return True
        if f.counter <= d.get("last_counter", 0):
            self.stats["replayed"] += 1
            log.warning(
                "frame from %s dropped: frame counter %d <= %d (replay or duplicate)",
                d["name"], f.counter, d["last_counter"],
            )
            return False
        d["last_counter"] = f.counter
        return True

    async def rx_loop(self):
        while True:
            f = await self.radio.rx.get()
            if f.dst not in (zb.NWK_COORDINATOR, zb.NWK_BROADCAST):
                continue
            if not self.check_counter(f):
                continue
            if f.ftype == zb.FT_JOIN_REQ:
                self.on_join(f)
            elif f.ftype == zb.FT_DATA:
                self.on_data(f)

    def on_join(self, f: zb.Frame):
        cap = f.payload[0]
        name, dtype, sleepy, model = f.payload[1:].decode(errors="replace").split("|")
        key = f.ieee_hex
        d = self.devices.get(key)
        if d is None:
            used = {x["nwk"] for x in self.devices.values()}
            nwk = random.choice([a for a in range(0x0001, 0xFFF7) if a not in used])
            d = self.devices[key] = {"nwk": nwk, "last_counter": f.counter}
            log.info("new device %s (%s) -> NWK 0x%04x", name, key, nwk)
        d.update({"name": name, "type": dtype, "sleepy": sleepy == "1", "model": model, "capability": cap})
        d.setdefault("state", {})
        self._save()
        self.send(zb.NWK_BROADCAST, f.ieee + struct.pack("<H", d["nwk"]), ftype=zb.FT_JOIN_RSP)
        self.publish_devices()

    def on_data(self, f: zb.Frame):
        d = self.devices.get(f.ieee_hex)
        if d is None:
            log.warning("data from unknown device %s ignored", f.ieee_hex)
            return
        if f.src != d["nwk"]:
            d["nwk"] = f.src  # NWK address may change (rejoin, conflict)
        _, cluster, zcl = zb.parse_aps(f.payload)
        seq, cmd, payload = zb.zcl_parse(zcl)
        m = zb.BY_CLUSTER.get(cluster)
        if m is None:
            return
        if cmd == zb.ZCL_REPORT:
            attrs = zb.parse_report(payload)
        elif cmd == zb.ZCL_READ_RSP:
            attrs = zb.parse_read_rsp(payload)
            fut = self.pending_reads.get((f.ieee_hex, cluster))
            if fut and not fut.done():
                fut.set_result(True)
        else:
            return
        if m.attribute in attrs:
            d["state"][m.name] = zb.from_raw(m, attrs[m.attribute])
        d["linkquality"] = max(0, min(255, int(f.link_budget + random.gauss(0, 6))))
        d["last_seen"] = now_iso()
        d.setdefault("batch_counter", f.counter)
        d["source"] = "read" if cmd == zb.ZCL_READ_RSP else "report"
        if cmd == zb.ZCL_REPORT:
            self.schedule_publish(f.ieee_hex)

    def schedule_publish(self, key: str):
        """A device reports one cluster per frame: publish once per burst."""
        if key in self.publish_tasks:
            self.publish_tasks[key].cancel()
        self.publish_tasks[key] = self.loop.call_later(0.4, self.publish_state, key)

    def publish_state(self, key: str):
        self.publish_tasks.pop(key, None)
        d = self.devices[key]
        msg = {
            **d["state"],
            "linkquality": d.get("linkquality"),
            "last_seen": d.get("last_seen"),
            # NWK frame counter of the first frame of the burst: unique per
            # measurement, used by the platform to detect duplicates.
            "frame_counter": d.pop("batch_counter", None),
            "source": d.get("source"),
            "device": {"ieee_address": key, "network_address": d["nwk"], "type": d["type"]},
        }
        self.publish(f"{BASE}/{d['name']}", msg)

    # -------------------------------------------------- attribute reads
    def by_name(self, name: str):
        for key, d in self.devices.items():
            if d["name"] == name or key == name:
                return key, d
        return None, None

    def enqueue_read(self, name: str, transaction: str):
        key, d = self.by_name(name)
        if d is None:
            self.publish(f"{BASE}/{name}/get/status", {"transaction": transaction, "state": "failed", "reason": "unknown device"})
            return
        q = self.read_queues.get(key)
        if q is None:
            q = self.read_queues[key] = asyncio.Queue()
            asyncio.create_task(self.read_worker(key, q))
        q.put_nowait(transaction)

    def read_status(self, d: dict, transaction: str, state: str, **extra):
        log.info("read %s %s -> %s %s", d["name"], transaction, state, extra or "")
        self.publish(
            f"{BASE}/{d['name']}/get/status",
            {"transaction": transaction, "state": state, "ts": now_iso(), **extra},
        )

    async def read_worker(self, key: str, q: asyncio.Queue):
        while True:
            transaction = await q.get()
            d = self.devices[key]
            start = time.monotonic()
            futures = {m.cluster: self.loop.create_future() for m in zb.MEASURES}
            for cluster, fut in futures.items():
                self.pending_reads[(key, cluster)] = fut
            attempt = 0
            while time.monotonic() - start < READ_TIMEOUT:
                missing = [c for c, fut in futures.items() if not fut.done()]
                if not missing:
                    break
                for cluster in missing:
                    m = zb.BY_CLUSTER[cluster]
                    self.zcl_seq = (self.zcl_seq + 1) & 0xFF
                    zcl = zb.zcl_frame(self.zcl_seq, zb.ZCL_READ, struct.pack("<H", m.attribute), server_to_client=False)
                    self.send(d["nwk"], zb.aps(cluster, zcl))
                if attempt == 0:
                    self.read_status(d, transaction, "sent", network_address=d["nwk"])
                elif attempt == 1:
                    self.read_status(d, transaction, "pending",
                                     reason="no Read Attributes Response: device asleep, retrying")
                attempt += 1
                await asyncio.wait([*(f for f in futures.values() if not f.done())], timeout=READ_RETRY)
            for cluster in futures:
                self.pending_reads.pop((key, cluster), None)
            if all(f.done() for f in futures.values()):
                d["batch_counter"] = d.get("last_counter")
                self.publish_state(key)
                self.read_status(d, transaction, "success", rtt_s=round(time.monotonic() - start, 2),
                                 data=dict(d["state"]))
            else:
                self.read_status(d, transaction, "expired", reason=f"no answer within {READ_TIMEOUT:.0f} s")

    async def run(self):
        await self.radio.open()
        self.start_mqtt()
        log.info("Zigbee network up, coordinator IEEE 0x%s, %d known devices", self.ieee.hex(), len(self.devices))

        async def autosave():
            while True:
                await asyncio.sleep(30)
                self._save()

        await asyncio.gather(self.rx_loop(), autosave())


async def main():
    await Coordinator().run()


if __name__ == "__main__":
    asyncio.run(main())
