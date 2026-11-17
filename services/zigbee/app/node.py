"""Simulated Zigbee sensor (router or sleepy end device).

* Joins the coordinator (Join Request -> Join Response with a 16-bit NWK address).
* Reports its attributes periodically (ZCL Report Attributes, one frame per cluster).
* Answers ZCL Read Attributes, **only while awake**: a sleepy end device keeps
  its radio off most of the time, so a read sent while it sleeps is lost.
* The NWK frame counter is persisted (reserved by blocks), so a restarted node
  never reuses a counter value: otherwise the coordinator would reject it as a replay.
"""

import asyncio
import logging
import os
import random
import struct
import time

import zigbee as zb

NAME = os.environ.get("NODE_NAME", "zigbee-node")
DEVICE_TYPE = os.environ.get("DEVICE_TYPE", "EndDevice")  # Router | EndDevice
SLEEPY = os.environ.get("SLEEPY", "false").lower() == "true"
REPORT_PERIOD = float(os.environ.get("REPORT_PERIOD", "10"))
AWAKE_S = float(os.environ.get("AWAKE_S", "5"))  # sleepy: radio on after each wake-up
SLEEP_CYCLE_S = float(os.environ.get("SLEEP_CYCLE_S", "30"))  # sleepy: wake-up period
# Per attribute report: 4 reports per measurement, so ~3 % of the measurements
INVALID_RATE = float(os.environ.get("INVALID_RATE", "0.008"))
RADIO_IF = os.environ["RADIO_IF"]
LINK_BUDGET = int(os.environ.get("LINK_BUDGET", "200"))
MODEL = os.environ.get("MODEL", "TP-THP-01")
STATE_FILE = "/data/node.json"
COUNTER_BLOCK = 1000

logging.basicConfig(level="INFO", format=f"%(asctime)s {NAME} %(levelname)s: %(message)s")
log = logging.getLogger("node")


class Counter:
    """Monotonic NWK frame counter, persisted by blocks of COUNTER_BLOCK values."""

    def __init__(self, state: dict):
        self.state = state
        self.value = state.get("counter_reserved", 0)
        self._reserve()

    def _reserve(self):
        self.state["counter_reserved"] = self.value + COUNTER_BLOCK
        zb.save_json(STATE_FILE, self.state)

    def next(self) -> int:
        self.value += 1
        if self.value >= self.state["counter_reserved"]:
            self._reserve()
        return self.value


class Sensor:
    def __init__(self):
        self.v = {
            "temperature": random.uniform(18, 24),
            "humidity": random.uniform(35, 60),
            "pressure": random.uniform(1005, 1020),
            "battery": random.uniform(70, 100),
        }

    def step(self):
        v = self.v
        v["temperature"] = min(max(v["temperature"] + random.gauss(0, 0.2), -10), 40)
        v["humidity"] = min(max(v["humidity"] + random.gauss(0, 0.5), 5), 95)
        v["pressure"] = min(max(v["pressure"] + random.gauss(0, 0.3), 950), 1050)
        if DEVICE_TYPE != "Router":  # routers are mains powered
            v["battery"] = max(v["battery"] - random.uniform(0, 0.05), 1)
        else:
            v["battery"] = 100

    def raw(self, m: zb.Measure, allow_invalid: bool = False) -> int:
        value = self.v[m.name]
        if allow_invalid and random.random() < INVALID_RATE:
            value = {"temperature": 85.0, "humidity": 130.0, "pressure": 1300, "battery": 127.5}[m.name]
            log.info("injecting invalid value %s=%s", m.name, value)
        return zb.to_raw(m, value)


class Node:
    def __init__(self):
        self.state = zb.load_json(STATE_FILE, {})
        if "ieee" not in self.state:
            self.state["ieee"] = os.urandom(8).hex()  # stands for the factory-burnt EUI-64
            zb.save_json(STATE_FILE, self.state)
        self.ieee = bytes.fromhex(self.state["ieee"])
        self.counter = Counter(self.state)
        self.nwk = zb.NWK_UNASSIGNED
        self.sec = zb.Security(zb.read_secret("/secrets/zigbee_network_key"))
        self.radio = zb.Radio(RADIO_IF, self.sec, self.ieee, LINK_BUDGET)
        self.sensor = Sensor()
        self.zcl_seq = random.randint(0, 255)
        self.awake_until = float("inf")  # non sleepy: always awake
        self.joined = asyncio.Event()

    def send(self, ftype: int, dst: int, payload: bytes):
        self.radio.send(zb.Frame(ftype, dst, self.nwk, self.ieee, self.counter.next(), payload))

    def awake(self) -> bool:
        return time.monotonic() < self.awake_until

    # ---------------------------------------------------------------- join
    async def join_loop(self):
        cap = 0x8E if DEVICE_TYPE == "Router" else (0x80 if SLEEPY else 0x88)  # MAC capability flags
        info = f"{NAME}|{DEVICE_TYPE}|{int(SLEEPY)}|{MODEL}".encode()
        while True:
            if not self.joined.is_set():
                log.info("sending Join Request (IEEE 0x%s)", self.ieee.hex())
            self.send(zb.FT_JOIN_REQ, zb.NWK_COORDINATOR, bytes([cap]) + info)
            # Retry quickly until joined, then re-announce every 5 min (device announce).
            try:
                await asyncio.wait_for(self._wait_joined_change(), 3 if not self.joined.is_set() else 300)
            except asyncio.TimeoutError:
                pass

    async def _wait_joined_change(self):
        if self.joined.is_set():
            await asyncio.sleep(3600)
        await self.joined.wait()

    # ------------------------------------------------------------- receive
    async def rx_loop(self):
        while True:
            f = await self.radio.rx.get()
            if f.ftype == zb.FT_JOIN_RSP and f.payload[:8] == self.ieee:
                (nwk,) = struct.unpack_from("<H", f.payload, 8)
                if not self.joined.is_set():
                    log.info("joined, NWK address 0x%04x", nwk)
                self.nwk = nwk
                self.joined.set()
            elif f.ftype == zb.FT_DATA and f.dst == self.nwk and self.joined.is_set():
                if not self.awake():
                    log.info("frame from 0x%04x lost: radio off (sleeping)", f.src)
                    continue
                self.handle_zcl(f)

    def handle_zcl(self, f: zb.Frame):
        _, cluster, zcl = zb.parse_aps(f.payload)
        seq, cmd, payload = zb.zcl_parse(zcl)
        if cmd != zb.ZCL_READ:
            return
        attrs = struct.unpack(f"<{len(payload) // 2}H", payload)
        records = []
        for a in attrs:
            m = zb.BY_CLUSTER.get(cluster)
            if m and m.attribute == a:
                records.append((a, zb.ZCL_STATUS_SUCCESS, m.zcl_type, self.sensor.raw(m)))
            else:
                records.append((a, zb.ZCL_UNSUPPORTED_ATTRIBUTE, 0, None))
        rsp = zb.zcl_frame(seq, zb.ZCL_READ_RSP, zb.read_rsp_payload(records), server_to_client=True)
        self.send(zb.FT_DATA, f.src, zb.aps(cluster, rsp))
        log.info("answered Read Attributes on %s", zb.CLUSTER_NAMES.get(cluster, hex(cluster)))

    # -------------------------------------------------------------- report
    def report(self):
        self.sensor.step()
        for m in zb.MEASURES:
            self.zcl_seq = (self.zcl_seq + 1) & 0xFF
            body = zb.report_payload([(m.attribute, m.zcl_type, self.sensor.raw(m, allow_invalid=True))])
            zcl = zb.zcl_frame(self.zcl_seq, zb.ZCL_REPORT, body, server_to_client=True)
            self.send(zb.FT_DATA, zb.NWK_COORDINATOR, zb.aps(m.cluster, zcl))
        log.info("reported %s", {k: round(v, 2) for k, v in self.sensor.v.items()})

    async def report_loop(self):
        await self.joined.wait()
        if not SLEEPY:
            while True:
                self.report()
                await asyncio.sleep(REPORT_PERIOD * random.uniform(0.9, 1.1))
        # Sleepy end device: wake up, report, listen AWAKE_S seconds, sleep.
        while True:
            self.awake_until = time.monotonic() + AWAKE_S
            log.info("wake up (radio on for %.0f s)", AWAKE_S)
            self.report()
            await asyncio.sleep(AWAKE_S)
            log.info("sleeping %.0f s", SLEEP_CYCLE_S - AWAKE_S)
            await asyncio.sleep(SLEEP_CYCLE_S - AWAKE_S)

    async def run(self):
        await self.radio.open()
        if SLEEPY:
            self.awake_until = 0  # radio off except during wake-up windows (join excepted)
        await asyncio.gather(self.rx_loop(), self.join_loop(), self.report_loop())


if __name__ == "__main__":
    asyncio.run(Node().run())
