"""Simulated Zigbee 3.0 coordinator: network formation, Trust Center, parent of
the sleepy devices, and Zigbee2MQTT-style bridge.

Network: PAN ID, extended PAN ID and network key generated at formation and
kept in /data (the non-volatile memory of a real coordinator).

Trust Center (centralized security):
  * accepts only devices whose install code was entered (the list of the
    install codes is the /secrets/zigbee_<name>.dev files)
  * sends the network key in an APS Transport-Key command encrypted with the
    key-transport key derived from the device link key
  * answers Request Key with a new unique TC link key, checked by Verify Key
  * checks the NWK frame counter of every device: replays/duplicates dropped

Parent of the sleepy end devices: frames for them are kept in the indirect
queue and delivered when the device sends a MAC Data Request; a frame not
fetched within 7.68 s (macTransactionPersistenceTime) is dropped, then the APS
layer retries (apscMaxFrameRetries = 3).

MQTT (Zigbee2MQTT format):
    zigbee2mqtt/<friendly_name>            device state (JSON)
    zigbee2mqtt/<friendly_name>/get        read request   {"transaction": "<id>"}
    zigbee2mqtt/<friendly_name>/get/status read progress  sent/pending/success/expired
    zigbee2mqtt/bridge/devices             device list with clusters (retained)
    zigbee2mqtt/bridge/state               online/offline (retained, LWT)

python coordinator.py --wireshark-keys   prints the keys to decrypt a capture
"""

import asyncio
import glob
import json
import logging
import os
import random
import ssl
import struct
import sys
import time
from collections import deque
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

import zigbee as zb

RADIO_IF = os.environ.get("RADIO_IF", "")
STATE_FILE = "/data/coordinator.json"
BASE = "zigbee2mqtt"
APS_ACK_WAIT_RX_ON = 1.5  # APS ACK wait, device with its radio always on

logging.basicConfig(level="INFO", format="%(asctime)s zigbee-coordinator %(levelname)s: %(message)s")
log = logging.getLogger("coordinator")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def mqtt_client(client_id: str) -> mqtt.Client:
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=False)
    c.username_pw_set(os.environ["MQTT_USER"], zb.read_secret(os.environ["MQTT_PASSWORD_FILE"]))
    c.tls_set(ca_certs=os.environ.get("MQTT_CA_FILE", "/secrets/mqtt_ca.crt"), tls_version=ssl.PROTOCOL_TLS_CLIENT)
    return c


class Coordinator:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.state = zb.load_json(STATE_FILE, {})
        if "network_key" not in self.state:  # network formation (first start only)
            self.state.update({
                "ieee": f"00124b{os.urandom(5).hex()}",
                "pan_id": random.randint(0x0001, 0xFFFE),
                "epid": os.urandom(8).hex(),
                "network_key": os.urandom(16).hex(),
                "key_seq": 0,
                "devices": {},
            })
            log.info("new network formed: PAN 0x%04x, channel %d, random network key", self.state["pan_id"], zb.CHANNEL)
        self.ieee = int(self.state["ieee"], 16)
        self.network_key = bytes.fromhex(self.state["network_key"])
        self.nwk_counter = zb.Counter(self.state, "nwk_counter_reserved", self._save)
        self.aps_counter = zb.Counter(self.state, "aps_counter_reserved", self._save)
        self.devices: dict[str, dict] = self.state["devices"]  # key: "0x<ieee>"
        self.install_codes = self.load_install_codes()
        self.radio = zb.Radio(RADIO_IF, self.ieee) if RADIO_IF else None
        self.nwk_seq = self.aps_seq = self.zcl_seq = 0
        self.indirect: dict[int, deque] = {}  # short address -> [(expiry, MacFrame)]
        self.assoc_pending: dict[int, deque] = {}  # IEEE -> association response kept for the device
        self.aps_waiters: dict[tuple[int, int], asyncio.Future] = {}  # (short, APS counter) -> ACK
        self.read_waiters: dict[tuple[str, int], asyncio.Future] = {}  # (ieee, cluster) -> response
        self.read_queues: dict[str, asyncio.Queue] = {}
        self.transactions: dict[str, float] = {}  # read requests seen (MQTT redelivery)
        self.publish_tasks: dict[str, asyncio.TimerHandle] = {}
        self.mqtt = None
        self._save()

    def _save(self):
        zb.save_json(STATE_FILE, self.state)

    @staticmethod
    def load_install_codes() -> dict[str, dict]:
        """Install codes entered in the Trust Center: IEEE -> {name, link key}."""
        out = {}
        for path in glob.glob("/secrets/zigbee_*.dev"):
            name = os.path.basename(path)[len("zigbee_"):-len(".dev")]
            d = zb.read_device_file(path)
            out[zb.eui(int(d["ieee"], 16))] = {"name": name, "link_key": zb.install_code_link_key(d["install_code"]).hex()}
        return out

    # ------------------------------------------------------------- MQTT
    def start_mqtt(self):
        c = mqtt_client("zigbee-coordinator")
        c.will_set(f"{BASE}/bridge/state", json.dumps({"state": "offline"}), qos=1, retain=True)
        c.reconnect_delay_set(1, 30)

        def on_connect(client, userdata, flags, reason, props):
            log.info("MQTT connected over TLS (%s)", reason)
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
        c.connect_async(os.environ.get("MQTT_HOST", "mosquitto"), int(os.environ.get("MQTT_PORT", "8883")), 30)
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
                "manufacturer": d.get("manufacturer"),
                "model_id": d.get("model"),
                "interview_completed": bool(d.get("model")),
                "link_key": "unique TC link key" if d.get("link_key_updated") else "install code",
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
            if d.get("joined")
        ]
        self.publish(f"{BASE}/bridge/devices", devices, retain=True)

    # ------------------------------------------------------- MAC / NWK out
    def by_short(self, short: int):
        for key, d in self.devices.items():
            if d["nwk"] == short:
                return key, d
        return None, None

    def pending_for(self, f: zb.MacFrame) -> bool:
        """Frame pending bit of the ACK of a Data Request."""
        if f.ftype != zb.MAC_CMD or f.payload[:1] != bytes([zb.CMD_DATA_REQ]):
            return False
        q = self.assoc_pending.get(f.src) if f.src_ext else self.indirect.get(f.src)
        now = time.monotonic()
        while q and q[0][0] < now:
            q.popleft()  # macTransactionPersistenceTime elapsed: frame dropped
        return bool(q)

    async def deliver(self, short: int, payload: bytes, sleepy: bool) -> bool:
        """MAC data frame to a child: direct (radio on) or indirect (sleepy)."""
        f = zb.MacFrame(zb.MAC_DATA, dst_pan=self.state["pan_id"], dst=short, src=zb.NWK_COORDINATOR,
                        ack_req=True, payload=payload)
        if sleepy:
            self.indirect.setdefault(short, deque()).append((time.monotonic() + zb.TRANSACTION_PERSISTENCE_S, f))
            return True
        return await self.radio.send(f) is not None

    async def send_nwk(self, d: dict, aps: bytes, secure: bool = True) -> bool:
        self.nwk_seq = (self.nwk_seq + 1) & 0xFF
        nf = zb.NwkFrame(zb.NWK_DATA, dst=d["nwk"], src=zb.NWK_COORDINATOR, seq=self.nwk_seq, payload=aps,
                         src64=self.ieee, secure=secure)
        if secure:
            nf.counter, nf.sec_src64, nf.key_seq = self.nwk_counter.next(), self.ieee, self.state["key_seq"]
        return await self.deliver(d["nwk"], nf.encode(self.network_key), d["sleepy"])

    async def send_aps_cmd(self, d: dict, payload: bytes, key_id: int, key: bytes, nwk_secure: bool = True):
        self.aps_seq = (self.aps_seq + 1) & 0xFF
        af = zb.ApsFrame(zb.APS_CMD, counter=self.aps_seq, payload=payload, secure=True, key_id=key_id,
                         sec_counter=self.aps_counter.next(), sec_src64=self.ieee)
        await self.send_nwk(d, af.encode(key), secure=nwk_secure)

    # ------------------------------------------------------------ MAC in
    async def rx_loop(self):
        while True:
            f = await self.radio.rx.get()
            try:
                if f.ftype == zb.MAC_CMD and f.payload:
                    await self.on_mac_command(f)
                elif f.ftype == zb.MAC_DATA:
                    await self.on_nwk(f)
            except (struct.error, IndexError, ValueError) as exc:
                log.warning("malformed frame dropped: %s", exc)

    async def on_mac_command(self, f: zb.MacFrame):
        cmd = f.payload[0]
        if cmd == zb.CMD_BEACON_REQ:
            await self.radio.send(zb.MacFrame(zb.MAC_BEACON, src_pan=self.state["pan_id"], src=zb.NWK_COORDINATOR,
                                              payload=zb.beacon_payload(int(self.state["epid"], 16), True)))
        elif cmd == zb.CMD_ASSOC_REQ and f.src_ext:
            self.on_association(f.src, f.payload[1])
        elif cmd == zb.CMD_DATA_REQ:
            await self.on_data_request(f)

    def on_association(self, ieee: int, cap: int):
        key = zb.eui(ieee)
        d = self.devices.get(key)
        if d is None:
            used = {x["nwk"] for x in self.devices.values()}
            nwk = random.choice([a for a in range(0x0001, 0xFFF7) if a not in used])  # stochastic addressing
            d = self.devices[key] = {"nwk": nwk, "nwk_counter": -1, "aps_counter": -1, "state": {}}
        router = bool(cap & zb.CAP_FFD)
        if d.get("awaiting_announce"):
            # the previous key transport did not end with a Device Announce: the device
            # may have been reset and only know its install code key
            d["failed_joins"] = d.get("failed_joins", 0) + 1
        d.update({"type": "Router" if router else "EndDevice", "sleepy": not cap & zb.CAP_RX_ON_IDLE, "cap": cap,
                  "joined": False, "awaiting_announce": True})
        tc = self.install_codes.get(key)
        d["name"] = tc["name"] if tc else key
        status = 0x00 if tc else 0x02  # 0x02: PAN access denied (no install code for this device)
        rsp = zb.MacFrame(zb.MAC_CMD, dst_pan=self.state["pan_id"], dst=ieee, dst_ext=True, src=self.ieee,
                          src_ext=True, ack_req=True, payload=struct.pack("<BHB", zb.CMD_ASSOC_RSP, d["nwk"], status))
        # The association response is always sent indirectly (802.15.4 §5.3.2.1)
        self.assoc_pending[ieee] = deque([(time.monotonic() + zb.TRANSACTION_PERSISTENCE_S, rsp)])
        if tc:
            log.info("association of %s (%s, %s) -> NWK 0x%04x", d["name"], key, d["type"], d["nwk"])
        else:
            log.warning("association refused: %s has no install code in the Trust Center", key)
            del self.devices[key]
        self._save()

    async def on_data_request(self, f: zb.MacFrame):
        q = self.assoc_pending.get(f.src) if f.src_ext else self.indirect.get(f.src)
        now = time.monotonic()
        while q and q[0][0] < now:
            q.popleft()
        if not q:
            return
        _, frame = q.popleft()
        frame.pending = bool(q)  # more frames kept: the device polls again
        ack = await self.radio.send(frame)
        if f.src_ext and frame.payload[0] == zb.CMD_ASSOC_RSP and ack is not None:
            status = frame.payload[3]
            if status == 0:
                # leave the device the time to take its new address
                self.loop.call_later(0.3, lambda: asyncio.create_task(self.transport_network_key(zb.eui(f.src))))

    async def transport_network_key(self, key: str):
        """Trust Center: network key to the new device, protected by its link key."""
        d = self.devices.get(key)
        if d is None:
            return
        install_code_key = self.install_codes[key]["link_key"]
        if not d.get("link_key") or d.get("failed_joins", 0) % 2 == 1:
            # first join, or every other attempt after a failed one (device reset)
            d.update({"link_key": install_code_key, "link_key_updated": False})
        link = bytes.fromhex(d["link_key"])
        payload = zb.transport_network_key(self.network_key, self.state["key_seq"], int(key, 16), self.ieee)
        # NWK not secured (the device has no network key yet), APS secured
        await self.send_aps_cmd(d, payload, zb.KEY_ID_TRANSPORT, zb.key_transport_key(link), nwk_secure=False)
        log.info("Transport Key (network key) to %s, encrypted with its %s", d["name"],
                 "unique TC link key" if d.get("link_key_updated") else "install code link key")

    # ------------------------------------------------------------ NWK in
    def aps_key(self, d: dict):
        def lookup(key_id: int, src64: int):
            if key_id == zb.KEY_ID_DATA:
                return bytes.fromhex(d.get("pending_link_key") or d["link_key"])
            return None
        return lookup

    def check_counter(self, d: dict, nf: zb.NwkFrame) -> bool:
        if nf.counter <= d.get("nwk_counter", -1):
            log.warning("frame from %s dropped: frame counter %d <= %d (replay or duplicate)",
                        d["name"], nf.counter, d["nwk_counter"])
            return False
        d["nwk_counter"] = nf.counter
        return True

    async def on_nwk(self, f: zb.MacFrame):
        try:
            nf = zb.NwkFrame.decode(f.payload, self.network_key)
        except zb.SecurityError as exc:
            log.warning("frame dropped: %s", exc)
            return
        if not nf.secure:
            return  # after joining, every NWK frame must be secured
        key = zb.eui(nf.sec_src64)
        d = self.devices.get(key)
        if d is None:
            log.warning("secured frame from unknown device %s ignored", key)
            return
        try:
            af = zb.ApsFrame.decode(nf.payload, self.aps_key(d))
        except zb.SecurityError as exc:
            log.warning("frame from %s dropped: %s", d["name"], exc)
            return
        announce = af.ftype == zb.APS_DATA and af.profile == zb.PROFILE_ZDO and af.cluster == zb.ZDO_DEVICE_ANNOUNCE
        if announce and d.get("awaiting_announce") and nf.counter <= d.get("nwk_counter", -1):
            # first frame after a key transport: a reset device starts its counter again
            log.info("%s was reset: frame counter restarts at %d", d["name"], nf.counter)
            d["nwk_counter"] = nf.counter - 1
        if not self.check_counter(d, nf):
            return
        if nf.src != d["nwk"]:
            d["nwk"] = nf.src  # NWK address may change (rejoin, conflict)
        d["linkquality"] = max(0, min(255, int(f.lqi + random.gauss(0, 6))))
        if af.ftype == zb.APS_ACK:
            fut = self.aps_waiters.get((d["nwk"], af.counter))
            if fut and not fut.done():
                fut.set_result(True)
        elif af.ftype == zb.APS_CMD:
            await self.on_aps_command(key, d, af)
        elif af.profile == zb.PROFILE_ZDO and af.cluster == zb.ZDO_DEVICE_ANNOUNCE:
            self.on_device_announce(key, d)
        elif af.profile == zb.PROFILE_HA:
            self.on_zcl(key, d, af, nf)

    async def on_aps_command(self, key: str, d: dict, af: zb.ApsFrame):
        cmd = af.payload[0]
        if cmd == zb.APS_REQUEST_KEY and af.payload[1] == zb.KEY_TYPE_TC_LINK and af.secure:
            new_key = os.urandom(16)
            d["pending_link_key"] = new_key.hex()
            await self.send_aps_cmd(d, zb.transport_link_key(new_key, int(key, 16), self.ieee), zb.KEY_ID_LOAD,
                                    zb.key_load_key(bytes.fromhex(d["link_key"])))
            log.info("Request Key from %s: new unique TC link key sent (Transport Key, key-load key)", d["name"])
        elif cmd == zb.APS_VERIFY_KEY and d.get("pending_link_key"):
            _, key_type, src64, hash_value = struct.unpack_from("<BBQ16s", af.payload)
            new_key = bytes.fromhex(d["pending_link_key"])
            ok = src64 == int(key, 16) and hash_value == zb.verify_key_hash(new_key)
            if ok:
                d["link_key"], d["link_key_updated"] = d.pop("pending_link_key"), True
                self._save()
                log.info("Verify Key from %s: hash correct, unique TC link key in use", d["name"])
                status = 0x00
            else:
                d.pop("pending_link_key", None)
                log.warning("Verify Key from %s: wrong hash", d["name"])
                status = 0xAD  # SECURITY_FAILURE
            await self.send_aps_cmd(d, struct.pack("<BBBQ", zb.APS_CONFIRM_KEY, status, key_type, int(key, 16)),
                                    zb.KEY_ID_DATA, new_key)

    def on_device_announce(self, key: str, d: dict):
        first = not d.get("joined")
        d.update({"joined": True, "awaiting_announce": False, "failed_joins": 0, "last_seen": now_iso()})
        self._save()
        log.info("Device Announce from %s (NWK 0x%04x)%s", d["name"], d["nwk"], "" if d.get("model") else ": interview")
        self.publish_devices()
        if first and not d.get("model"):
            asyncio.create_task(self.interview(key))

    async def interview(self, key: str):
        """Like Zigbee2MQTT: reads the Basic cluster (manufacturer, model, power source)."""
        d = self.devices[key]
        attrs = struct.pack("<3H", zb.ATTR_MANUFACTURER, zb.ATTR_MODEL, zb.ATTR_POWER_SOURCE)
        await asyncio.sleep(3)  # after the link key update
        for _ in range(5):
            res = await self.read_cluster(key, zb.CLUSTER_BASIC, attrs)
            if res:
                d["manufacturer"], d["model"] = res.get(zb.ATTR_MANUFACTURER), res.get(zb.ATTR_MODEL)
                self._save()
                log.info("interview of %s done: %s %s", d["name"], d["manufacturer"], d["model"])
                self.publish_devices()
                return
            await asyncio.sleep(5)

    def on_zcl(self, key: str, d: dict, af: zb.ApsFrame, nf: zb.NwkFrame):
        seq, cmd, payload = zb.zcl_parse(af.payload)
        if cmd == zb.ZCL_READ_RSP:
            attrs = zb.parse_read_rsp(payload)
            fut = self.read_waiters.get((key, af.cluster))
            if fut and not fut.done():
                fut.set_result(attrs)
        elif cmd == zb.ZCL_REPORT:
            attrs = zb.parse_report(payload)
        else:
            return
        if not d.get("joined"):  # frames from a device that did not announce itself yet
            d["joined"] = True
            self.publish_devices()
        m = zb.BY_CLUSTER.get(af.cluster)
        if m is None:
            return
        if m.attribute in attrs:
            d["state"][m.name] = zb.from_raw(m, attrs[m.attribute])
        d["last_seen"] = now_iso()
        d.setdefault("batch_counter", nf.counter)
        d["source"] = "read" if cmd == zb.ZCL_READ_RSP else "report"
        # Reports, and read responses nobody waits for (e.g. a request sent before a
        # coordinator restart): published like Zigbee2MQTT does
        if cmd == zb.ZCL_REPORT or (key, af.cluster) not in self.read_waiters:
            self.schedule_publish(key)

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
    async def read_cluster(self, key: str, cluster: int, attrs: bytes, on_retry=None) -> dict | None:
        """ZCL Read Attributes with APS acknowledgement and APS retries.
        Sleepy device: each attempt waits in the indirect queue (7.68 s)."""
        d = self.devices[key]
        fut = self.loop.create_future()
        self.read_waiters[(key, cluster)] = fut
        try:
            self.zcl_seq = (self.zcl_seq + 1) & 0xFF
            zcl = zb.zcl_frame(self.zcl_seq, zb.ZCL_READ, attrs, server_to_client=False)
            wait = zb.TRANSACTION_PERSISTENCE_S + 0.3 if d["sleepy"] else APS_ACK_WAIT_RX_ON
            for attempt in range(1 + zb.APS_MAX_FRAME_RETRIES):
                self.aps_seq = (self.aps_seq + 1) & 0xFF
                aps = zb.ApsFrame(zb.APS_DATA, counter=self.aps_seq, ack_req=True, cluster=cluster, payload=zcl)
                await self.send_nwk(d, aps.encode())
                try:
                    return await asyncio.wait_for(asyncio.shield(fut), wait)
                except asyncio.TimeoutError:
                    if on_retry:
                        on_retry(attempt + 1)
            return None
        finally:
            self.read_waiters.pop((key, cluster), None)

    def by_name(self, name: str):
        for key, d in self.devices.items():
            if d["name"] == name or key == name:
                return key, d
        return None, None

    def enqueue_read(self, name: str, transaction: str):
        now = time.monotonic()
        self.transactions = {t: ts for t, ts in self.transactions.items() if now - ts < 600}
        if transaction and transaction in self.transactions:
            log.info("read %s already received (MQTT redelivery): ignored", transaction)
            return
        self.transactions[transaction] = now
        key, d = self.by_name(name)
        if d is None or not d.get("joined"):
            self.publish(f"{BASE}/{name}/get/status",
                         {"transaction": transaction, "state": "failed", "reason": "unknown device"})
            return
        q = self.read_queues.get(key)
        if q is None:
            q = self.read_queues[key] = asyncio.Queue()
            asyncio.create_task(self.read_worker(key, q))
        q.put_nowait(transaction)

    def read_status(self, d: dict, transaction: str, state: str, **extra):
        log.info("read %s %s -> %s %s", d["name"], transaction, state, extra or "")
        self.publish(f"{BASE}/{d['name']}/get/status",
                     {"transaction": transaction, "state": state, "ts": now_iso(), **extra})

    async def read_worker(self, key: str, q: asyncio.Queue):
        while True:
            transaction = await q.get()
            d = self.devices[key]
            start = time.monotonic()
            if d["sleepy"]:
                self.read_status(d, transaction, "sent", network_address=d["nwk"])
                self.read_status(d, transaction, "pending", reason=(
                    "sleepy device: request kept by its parent (indirect transmission) "
                    "until its next MAC Data Request"))
                on_retry = lambda n: self.read_status(d, transaction, "pending", reason=(  # noqa: E731
                    f"not fetched within 7.68 s (device asleep): APS retry {n}/{zb.APS_MAX_FRAME_RETRIES}"))
            else:
                self.read_status(d, transaction, "sent", network_address=d["nwk"])
                on_retry = lambda n: self.read_status(d, transaction, "pending", reason=(  # noqa: E731
                    f"no APS acknowledgement: retry {n}/{zb.APS_MAX_FRAME_RETRIES}"))
            # One Read Attributes per cluster, sent together (kept together by the parent)
            results = await asyncio.gather(*(
                self.read_cluster(key, m.cluster, struct.pack("<H", m.attribute), on_retry if i == 0 else None)
                for i, m in enumerate(zb.MEASURES)))
            if all(results):
                for m, res in zip(zb.MEASURES, results):
                    if m.attribute in res:
                        d["state"][m.name] = zb.from_raw(m, res[m.attribute])
                d["batch_counter"] = d.get("nwk_counter")
                d["source"] = "read"
                self.publish_state(key)
                self.read_status(d, transaction, "success", rtt_s=round(time.monotonic() - start, 2),
                                 data=dict(d["state"]))
            else:
                self.read_status(d, transaction, "expired", reason=(
                    f"no answer after {1 + zb.APS_MAX_FRAME_RETRIES} APS attempts"
                    + (" (device asleep: request never fetched from its parent)" if d["sleepy"] else "")))

    async def run(self):
        self.radio.pan, self.radio.short = self.state["pan_id"], zb.NWK_COORDINATOR
        self.radio.pending_for = self.pending_for
        await self.radio.open()
        self.start_mqtt()
        log.info("Zigbee network up: coordinator / Trust Center %s, PAN 0x%04x, %d install codes, %d known devices",
                 zb.eui(self.ieee), self.state["pan_id"], len(self.install_codes), len(self.devices))

        async def autosave():
            while True:
                await asyncio.sleep(30)
                self._save()

        await asyncio.gather(self.rx_loop(), autosave())


def wireshark_keys():
    """Keys to enter in Wireshark (Preferences > Protocols > ZigBee > Pre-configured Keys)."""
    state = zb.load_json(STATE_FILE, {})
    print(f"network key            {state['network_key']}")
    for key, tc in Coordinator.load_install_codes().items():
        d = state.get("devices", {}).get(key, {})
        print(f"install code link key  {tc['link_key']}   {tc['name']} ({key})")
        if d.get("link_key_updated"):
            print(f"unique TC link key     {d['link_key']}   {tc['name']} ({key})")


async def main():
    await Coordinator().run()


if __name__ == "__main__":
    if "--wireshark-keys" in sys.argv:
        wireshark_keys()
    else:
        asyncio.run(main())
