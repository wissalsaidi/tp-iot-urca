"""Thread node agent.

One container = one simulated Thread device (ot-cli process). Roles:

* ``br``     : FTD that forms the network, becomes Leader, runs the on-mesh
               Commissioner, registers a Thread service (anycast address used by
               sensors to reach it) and bridges CoAP <-> MQTT.
* ``router`` : FTD sensor that joins and is promoted to Router.
* ``med``    : MTD sensor, Minimal End Device (radio always on).
* ``sed``    : MTD sensor, Sleepy End Device (polls its parent periodically).

Sensor nodes expose CoAP resource ``/sensor`` (GET returns the last
measurement) and push each measurement with a NON CoAP POST to ``/telemetry``
on the border node.
"""

import asyncio
import binascii
import json
import logging
import os
import random
import re
import ssl
import sys
import time
from datetime import datetime, timezone

from otcli import OtCli, OtError

ROLE = os.environ.get("NODE_ROLE", "router")
NODE_ID = int(os.environ.get("NODE_ID", "2"))
NODE_NAME = os.environ.get("NODE_NAME", f"thread-{ROLE}-{NODE_ID}")
RADIO_IF = os.environ.get("RADIO_IF", "127.0.0.1")
PERIOD = float(os.environ.get("TELEMETRY_PERIOD", "10"))
INVALID_RATE = float(os.environ.get("INVALID_RATE", "0.03"))
SED_POLL_MS = int(os.environ.get("SED_POLL_PERIOD_MS", "15000"))
NETWORK_NAME = os.environ.get("THREAD_NETWORK_NAME", "TP-IoT-URCA")
CHANNEL = int(os.environ.get("THREAD_CHANNEL", "15"))
PSKD_FILE = os.environ.get("THREAD_PSKD_FILE", "/secrets/thread_pskd")

SERVICE_ENTERPRISE = 44970  # Thread Group enterprise number, used in OT examples
SERVICE_DATA = "7470696f74"  # "tpiot"
POLL_PENDING_AFTER = 3.0  # s without answer -> state "pending"
POLL_GIVE_UP = 60.0  # s, hard limit on the gateway side

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format=f"%(asctime)s {NODE_NAME} %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("agent")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def read_secret(path: str) -> str:
    with open(path, encoding="ascii") as f:
        return f.read().strip()


async def wait_state(cli: OtCli, wanted: set[str], timeout: float = 300) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = await cli.value("state")
        if state in wanted:
            return state
        await asyncio.sleep(1)
    raise TimeoutError(f"state not in {wanted}")


async def has_active_dataset(cli: OtCli) -> bool:
    try:
        await cli.cmd("dataset active")
        return True
    except OtError:
        return False


async def mesh_local_prefix(cli: OtCli) -> str:
    """Return the first 4 hextets of the mesh-local prefix, e.g. 'fd12:3456:789a:1'."""
    mleid = await cli.value("ipaddr mleid")
    groups = expand_ipv6(mleid).split(":")
    return ":".join(groups[:4])


def expand_ipv6(addr: str) -> str:
    import ipaddress

    return ipaddress.IPv6Address(addr).exploded


# --------------------------------------------------------------------------
# Sensor node
# --------------------------------------------------------------------------
class SensorModel:
    """Random walk around plausible indoor values; battery drains slowly."""

    def __init__(self):
        self.t = random.uniform(18, 24)
        self.h = random.uniform(35, 60)
        self.p = random.uniform(1005, 1020)
        self.b = random.uniform(80, 100)

    def step(self) -> dict:
        self.t = min(max(self.t + random.gauss(0, 0.2), -10), 40)
        self.h = min(max(self.h + random.gauss(0, 0.5), 5), 95)
        self.p = min(max(self.p + random.gauss(0, 0.3), 950), 1050)
        self.b = max(self.b - random.uniform(0, 0.05), 1)
        m = {"t": round(self.t, 2), "h": round(self.h, 1), "p": round(self.p, 1), "b": int(self.b)}
        if random.random() < INVALID_RATE:
            # Deliberately out-of-range value: the platform must reject it.
            key = random.choice(list(m))
            m[key] = {"t": 85.0, "h": 130.0, "p": 1300.0, "b": 140}[key]
            log.info("injecting invalid value %s=%s", key, m[key])
        return m


async def link_quality(cli: OtCli) -> dict:
    """Routers (FTD): best average RSSI (dBm) towards a router neighbour.
    End devices (MTD, no neighbour table): link quality (0-3) to the parent."""
    if ROLE == "router":
        best = None
        for line in await cli.try_cmd("neighbor table") or []:
            cols = [c.strip() for c in line.strip("|").split("|")]
            if len(cols) >= 4 and cols[0] == "R":
                try:
                    rssi = int(cols[3])
                except ValueError:
                    continue
                best = rssi if best is None else max(best, rssi)
        return {"q": best} if best is not None else {}
    for line in await cli.try_cmd("parent") or []:
        if line.startswith("Link Quality In:"):
            return {"l": int(line.split(":")[1])}
    return {}


async def run_sensor(cli: OtCli):
    pskd = read_secret(PSKD_FILE)

    if not await has_active_dataset(cli):
        await cli.cmd("ifconfig up")
        while True:
            log.info("no credentials yet: starting Joiner (PSKd from secrets)")
            await cli.try_cmd(f"joiner start {pskd}")
            result = await wait_event(cli, ("Join success", "Join failed"), timeout=60)
            if result and result.startswith("Join success"):
                log.info("joined the Thread network")
                break
            log.warning("join failed (%s), retrying in 5 s", result)
            await asyncio.sleep(5)

    if ROLE == "router":
        await cli.cmd("routerselectionjitter 3")
    elif ROLE == "med":
        await cli.cmd("mode rn")
    elif ROLE == "sed":
        await cli.cmd("mode -")
        await cli.cmd(f"pollperiod {SED_POLL_MS}")

    await cli.cmd("ifconfig up")
    await cli.cmd("thread start")
    state = await wait_state(cli, {"child", "router", "leader"})
    log.info("attached as %s", state)
    if ROLE == "router":
        state = await wait_state(cli, {"router", "leader"}, timeout=180)
        log.info("promoted to %s", state)

    eui64 = (await cli.value("eui64")).lower()
    mleid = await cli.value("ipaddr mleid")
    iid = "".join(expand_ipv6(mleid).split(":")[4:])
    log.info("EUI-64 %s, ML-EID %s", eui64, mleid)

    await cli.cmd("coap start")
    await cli.cmd("coap resource sensor")
    asyncio.create_task(drain_events(cli))

    model = SensorModel()
    # The sequence number survives restarts (kept in the node volume): after a
    # reboot the node must not reuse numbers, or the platform would take its
    # new measurements for duplicates.
    seq_file = "/data/seq"
    try:
        seq = int(open(seq_file).read())
    except (OSError, ValueError):
        seq = 0
    hello_every = max(1, int(300 / PERIOD))
    while True:
        prefix = await mesh_local_prefix(cli)
        # Service ALOC (service id 0): anycast address of the border node.
        dest = f"{prefix}:0:ff:fe00:fc10"
        if seq % hello_every == 0:
            hello = {"id": eui64, "a": iid, "n": NODE_NAME, "r": ROLE}
            await cli.try_cmd(f"coap post {dest} telemetry non-con {compact(hello)}")
        seq += 1
        with open(seq_file, "w") as f:
            f.write(str(seq))
        m = model.step()
        payload = {"id": eui64, "a": iid, "s": seq, **m}
        payload.update(await link_quality(cli))
        # Current Thread role (roles are dynamic: a router can become Leader)
        payload["m"] = (await cli.value("state"))[:1].upper()  # L(eader) R(outer) C(hild)
        body = compact(payload)
        await cli.try_cmd(f"coap set {body}")
        await cli.try_cmd(f"coap post {dest} telemetry non-con {body}")
        log.info("sent %s", body)
        await asyncio.sleep(PERIOD * random.uniform(0.9, 1.1))


def compact(obj: dict) -> str:
    s = json.dumps(obj, separators=(",", ":"))
    assert len(s) < 120, f"payload too long ({len(s)}): {s}"
    return s


async def wait_event(cli: OtCli, prefixes, timeout: float):
    try:
        async with asyncio.timeout(timeout):
            while True:
                ev = await cli.events.get()
                if ev.startswith(prefixes):
                    return ev
    except TimeoutError:
        return None


# --------------------------------------------------------------------------
# Border node (Leader + Commissioner + CoAP/MQTT bridge)
# --------------------------------------------------------------------------
REQ_RE = re.compile(r"^coap request from (\S+) (\w+)(?: OBS=\d+)?(?: with payload: ([0-9a-fA-F]+))?")
RESP_RE = re.compile(r"^coap response from (\S+)(?: OBS=\d+)?(?: with payload: ([0-9a-fA-F]+))?")
RESP_ERR_RE = re.compile(r"^coap receive response error (\d+): (\S+)")


class Border:
    def __init__(self, cli: OtCli):
        self.cli = cli
        self.loop = asyncio.get_running_loop()
        self.registry_path = "/data/registry.json"
        self.registry: dict[str, dict] = self._load_registry()
        self.prefix = ""
        self.outstanding: dict[str, dict] = {}  # ml-eid -> poll job
        self.node_queues: dict[str, asyncio.Queue] = {}
        self.mqtt = None

    # ---- registry (node id -> stable ML-EID), persisted across restarts ----
    def _load_registry(self) -> dict:
        try:
            with open(self.registry_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_registry(self):
        tmp = self.registry_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.registry, f)
        os.replace(tmp, self.registry_path)

    # ---- MQTT ----
    def start_mqtt(self):
        import paho.mqtt.client as mqtt

        user = os.environ["MQTT_USER"]
        password = read_secret(os.environ["MQTT_PASSWORD_FILE"])
        c = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"gw-{NODE_NAME}",
            clean_session=False,  # keep QoS1 poll requests while we are away
        )
        c.username_pw_set(user, password)
        status_topic = f"status/gateway/{NODE_NAME}"
        c.will_set(status_topic, json.dumps({"state": "offline"}), qos=1, retain=True)
        c.reconnect_delay_set(min_delay=1, max_delay=30)
        # TLS: the broker certificate is checked against the private CA (name "mosquitto")
        c.tls_set(ca_certs=os.environ.get("MQTT_CA_FILE", "/secrets/mqtt_ca.crt"), tls_version=ssl.PROTOCOL_TLS_CLIENT)

        def on_connect(client, userdata, flags, reason, props):
            log.info("MQTT connected over TLS (%s)", reason)
            client.publish(status_topic, json.dumps({"state": "online", "ts": now_iso()}), qos=1, retain=True)
            client.subscribe("cmd/thread/+/poll", qos=1)
            for node_id, info in self.registry.items():
                self.publish_info(node_id, info)

        def on_message(client, userdata, msg):
            node_id = msg.topic.split("/")[2]
            try:
                req = json.loads(msg.payload)
                request_id = str(req["request_id"])
            except (ValueError, KeyError, TypeError):
                log.warning("bad poll request on %s", msg.topic)
                return
            self.loop.call_soon_threadsafe(self.enqueue_poll, node_id, request_id)

        c.on_connect = on_connect
        c.on_message = on_message
        c.connect_async(os.environ.get("MQTT_HOST", "mosquitto"), int(os.environ.get("MQTT_PORT", "8883")), 30)
        c.loop_start()
        self.mqtt = c

    def publish(self, topic: str, payload: dict, retain: bool = False):
        if self.mqtt:
            self.mqtt.publish(topic, json.dumps(payload), qos=1, retain=retain)

    def publish_info(self, node_id: str, info: dict):
        self.publish(f"iot/thread/{node_id}/info", {"network": "thread", "node_id": node_id, **info}, retain=True)

    # ---- network bootstrap ----
    async def bootstrap(self):
        cli = self.cli
        if not await has_active_dataset(cli):
            log.info("creating a new Thread network (random network key, kept in the node settings)")
            await cli.cmd("dataset init new")
            await cli.cmd(f"dataset networkname {NETWORK_NAME}")
            await cli.cmd(f"dataset channel {CHANNEL}")
            await cli.cmd("dataset commit active")
        await cli.cmd("ifconfig up")
        await cli.cmd("thread start")
        state = await wait_state(cli, {"leader", "router"})
        log.info("border node is %s", state)

        await cli.cmd("coap start")
        await cli.cmd("coap resource telemetry")
        # CON requests: 2 s ACK timeout, 2 retransmissions (~21 s worst case),
        # enough for a SED that polls its parent every 15 s.
        await cli.try_cmd("coap parameters request 2000 3 2 2")
        await cli.try_cmd(f"service add {SERVICE_ENTERPRISE} {SERVICE_DATA} 00")
        await cli.try_cmd("netdata register")
        self.prefix = await mesh_local_prefix(cli)
        log.info("mesh-local prefix %s::/64", self.prefix)
        asyncio.create_task(self.commissioner_loop())
        asyncio.create_task(self.status_loop())

    async def status_loop(self):
        """Publish the border node's own Thread role (it may not be the Leader)."""
        while True:
            role = await self.cli.try_cmd("state")
            if role:
                self.publish(f"status/gateway/{NODE_NAME}",
                             {"state": "online", "thread_role": role[0], "ts": now_iso()}, retain=True)
            await asyncio.sleep(20)

    async def commissioner_loop(self):
        pskd = read_secret(PSKD_FILE)
        while True:
            state = await self.cli.try_cmd("commissioner state")
            if not state or state[0] != "active":
                await self.cli.try_cmd("commissioner start")
                for _ in range(30):
                    s = await self.cli.try_cmd("commissioner state")
                    if s and s[0] == "active":
                        break
                    await asyncio.sleep(1)
            # Accept any joiner that proves knowledge of the PSKd (DTLS).
            await self.cli.try_cmd(f"commissioner joiner add * {pskd} 900")
            await asyncio.sleep(600)

    # ---- CoAP events ----
    async def event_loop(self):
        while True:
            ev = await self.cli.events.get()
            if m := REQ_RE.match(ev):
                self.on_request(m.group(1), m.group(2), m.group(3))
            elif m := RESP_RE.match(ev):
                self.on_response(m.group(1), m.group(2))
            elif m := RESP_ERR_RE.match(ev):
                self.on_response_error(m.group(2))

    def on_request(self, src: str, method: str, hexpayload: str | None):
        if method != "POST" or not hexpayload:
            return
        try:
            data = json.loads(binascii.unhexlify(hexpayload))
            node_id = str(data["id"]).lower()
            ml_eid = str(expand_ipv6(f"{self.prefix}:{':'.join(re.findall('....', data['a']))}"))
        except (ValueError, KeyError, TypeError, binascii.Error) as exc:
            log.warning("malformed telemetry from %s: %s", src, exc)
            return
        info = self.registry.get(node_id, {})
        changed = info.get("ml_eid") != ml_eid
        info["ml_eid"] = ml_eid
        if "n" in data:  # hello message
            changed |= info.get("name") != data["n"] or info.get("role") != data.get("r")
            info["name"] = data["n"]
            info["role"] = data.get("r")
        self.registry[node_id] = info
        if changed:
            self._save_registry()
            self.publish_info(node_id, info)
        if "s" in data:
            self.publish_telemetry(node_id, data, source="push", src=src)

    def publish_telemetry(self, node_id: str, data: dict, source: str, src: str):
        info = self.registry.get(node_id, {})
        msg = {
            "network": "thread",
            "node_id": node_id,
            "name": info.get("name"),
            "seq": data.get("s"),
            "ts_gateway": now_iso(),
            "source": source,  # push (periodic POST) or poll (GET on demand)
            "measurements": {
                "temperature": data.get("t"),
                "humidity": data.get("h"),
                "pressure": data.get("p"),
                "battery": data.get("b"),
            },
            "link": {"rssi_dbm": data.get("q"), "link_quality": data.get("l")},
            "meta": {"ml_eid": info.get("ml_eid"), "src_addr": src, "role": info.get("role"),
                     "thread_state": {"L": "leader", "R": "router", "C": "child"}.get(data.get("m"))},
        }
        self.publish(f"iot/thread/{node_id}/telemetry", msg)

    # ---- polling (CoAP GET on the stable ML-EID) ----
    def enqueue_poll(self, node_id: str, request_id: str):
        node_id = node_id.lower()
        info = self.registry.get(node_id)
        if not info or not info.get("ml_eid"):
            self.poll_status(node_id, request_id, "failed", reason="unknown node")
            return
        q = self.node_queues.get(node_id)
        if q is None:
            q = self.node_queues[node_id] = asyncio.Queue()
            asyncio.create_task(self.poll_worker(node_id, q))
        q.put_nowait(request_id)

    def poll_status(self, node_id: str, request_id: str, state: str, **extra):
        log.info("poll %s %s -> %s %s", node_id, request_id, state, extra or "")
        self.publish(
            f"iot/thread/{node_id}/poll/status",
            {"request_id": request_id, "node_id": node_id, "state": state, "ts": now_iso(), **extra},
        )

    async def poll_worker(self, node_id: str, q: asyncio.Queue):
        """One outstanding GET per node: responses are matched by address."""
        while True:
            request_id = await q.get()
            addr = self.registry[node_id]["ml_eid"]
            fut = self.loop.create_future()
            job = {"node_id": node_id, "request_id": request_id, "future": fut, "sent": time.monotonic()}
            self.outstanding[addr] = job
            out = await self.cli.try_cmd(f"coap get {addr} sensor con")
            if out is None:
                self.outstanding.pop(addr, None)
                self.poll_status(node_id, request_id, "failed", reason="send error")
                continue
            self.poll_status(node_id, request_id, "sent", address=addr)
            try:
                await asyncio.wait_for(asyncio.shield(fut), POLL_PENDING_AFTER)
            except asyncio.TimeoutError:
                self.poll_status(node_id, request_id, "pending", reason="no answer yet (node asleep or retransmitting)")
            try:
                ok, payload = await asyncio.wait_for(fut, POLL_GIVE_UP)
            except asyncio.TimeoutError:
                ok, payload = False, "gateway timeout"
            self.outstanding.pop(addr, None)
            if ok:
                rtt = round(time.monotonic() - job["sent"], 2)
                self.poll_status(node_id, request_id, "success", rtt_s=rtt, data=payload)
                self.publish_telemetry(node_id, payload, source="poll", src=addr)
            else:
                self.poll_status(node_id, request_id, "expired", reason=payload)

    def on_response(self, src: str, hexpayload: str | None):
        job = self.outstanding.get(str(expand_ipv6(src)))
        if not job or job["future"].done():
            return
        try:
            data = json.loads(binascii.unhexlify(hexpayload or ""))
            job["future"].set_result((True, data))
        except (ValueError, binascii.Error):
            job["future"].set_result((False, "malformed response"))

    def on_response_error(self, reason: str):
        # The CLI does not print the peer of a failed request. Every request
        # uses the same CoAP parameters, so the oldest one times out first.
        pending = [j for j in self.outstanding.values() if not j["future"].done()]
        if pending:
            oldest = min(pending, key=lambda j: j["sent"])
            oldest["future"].set_result((False, f"CoAP {reason}"))


async def main():
    binary = "ot-cli-mtd" if ROLE in ("med", "sed") else "ot-cli-ftd"
    cli = OtCli(binary, NODE_ID, RADIO_IF)
    await cli.start()
    await asyncio.sleep(0.5)
    if ROLE == "br":
        border = Border(cli)
        # Keep stored ML-EIDs keyed by expanded form for response matching.
        border.registry = {
            k: {**v, "ml_eid": expand_ipv6(v["ml_eid"])} if v.get("ml_eid") else v
            for k, v in border.registry.items()
        }
        border.start_mqtt()
        events = asyncio.create_task(border.event_loop())
        await border.bootstrap()
        await events
    else:
        await run_sensor(cli)


async def drain_events(cli: OtCli):
    """Sensor nodes: the CLI answers GETs itself; we only log them."""
    while True:
        ev = await cli.events.get()
        if ev.startswith("coap request from"):
            log.info("served %s", ev.split(" with payload")[0])


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
