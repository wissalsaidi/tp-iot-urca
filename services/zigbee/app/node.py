"""Simulated Zigbee 3.0 sensor (router or sleepy end device).

Joining (Zigbee 3.0, install code):
  1. Beacon Request -> Beacon (PAN ID, extended PAN ID, permit join)
  2. MAC Association Request -> Data Request -> Association Response (16-bit address)
  3. the Trust Center sends the network key in an APS Transport-Key command,
     encrypted with the key-transport key derived from our install code link key
  4. Device Announce (ZDO, broadcast, NWK secured)
  5. Request Key -> Transport Key (new unique TC link key) -> Verify Key -> Confirm Key

Then:
  * ZCL Report Attributes (one frame per cluster) every REPORT_PERIOD
  * answers ZCL Read Attributes (Basic cluster during the interview, measures on demand)
  * a sleepy end device keeps its radio off; it wakes up every POLL_PERIOD and sends a
    MAC Data Request to its parent, which then delivers the frames kept for it
    (indirect transmission). Frames older than 7.68 s are dropped by the parent.
  * frame counters (NWK, APS) reserved by blocks and persisted: never reused after a restart
  * the parent's frame counter is checked: a replayed frame from the coordinator is dropped
  * parent lost (no MAC ACK several times) -> rejoin, keeping the keys
"""

import asyncio
import logging
from contextlib import asynccontextmanager
import os
import random
import struct
import time

import zigbee as zb

NAME = os.environ.get("NODE_NAME", "zigbee-node")
DEVICE_TYPE = os.environ.get("DEVICE_TYPE", "EndDevice")  # Router | EndDevice
SLEEPY = os.environ.get("SLEEPY", "false").lower() == "true"
REPORT_PERIOD = float(os.environ.get("REPORT_PERIOD", "10"))
POLL_PERIOD = float(os.environ.get("POLL_PERIOD", "5"))  # sleepy: Data Request interval
# Per attribute report: 4 reports per measurement, so ~3 % of the measurements
INVALID_RATE = float(os.environ.get("INVALID_RATE", "0.008"))
RADIO_IF = os.environ["RADIO_IF"]
LINK_BUDGET = int(os.environ.get("LINK_BUDGET", "200"))
MANUFACTURER = "URCA TP"
MODEL = os.environ.get("MODEL", "TP-THP-01")
STATE_FILE = "/data/node.json"
PARENT_LOST_AFTER = 4  # consecutive unacknowledged frames to the parent
RX_WINDOW_S = 0.3  # sleepy: radio kept on after the ACK of a Data Request with "frame pending"

logging.basicConfig(level="INFO", format=f"%(asctime)s {NAME} %(levelname)s: %(message)s")
log = logging.getLogger("node")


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
        factory = zb.read_device_file(f"/secrets/zigbee_{NAME}.dev")  # "printed on the device"
        self.ieee = int(factory["ieee"], 16)
        self.state = zb.load_json(STATE_FILE, {})
        if self.state.get("ieee") != factory["ieee"]:  # new device (or new identity): factory reset
            self.state = {"ieee": factory["ieee"]}
        self.ic_link_key = zb.install_code_link_key(factory["install_code"])
        if "link_key" not in self.state:
            self.state["link_key"] = self.ic_link_key.hex()
            self.state["link_key_source"] = "install code"
        save = lambda: zb.save_json(STATE_FILE, self.state)  # noqa: E731
        save()
        self.nwk_counter = zb.Counter(self.state, "nwk_counter_reserved", save)
        self.aps_counter = zb.Counter(self.state, "aps_counter_reserved", save)
        self.save = save
        self.cap = zb.CAP_ALLOC_ADDR | (zb.CAP_FFD | zb.CAP_MAINS | zb.CAP_RX_ON_IDLE if DEVICE_TYPE == "Router"
                                        else (0 if SLEEPY else zb.CAP_RX_ON_IDLE))
        self.radio = zb.Radio(RADIO_IF, self.ieee, LINK_BUDGET)
        self.sensor = Sensor()
        self.zcl_seq = random.randint(0, 255)
        self.nwk_seq = random.randint(0, 255)
        self.aps_seq = random.randint(0, 255)
        self.joined = asyncio.Event()
        self.lost_acks = 0
        self.inbox: asyncio.Queue = asyncio.Queue()  # MAC frames received while (re)joining
        self.awake_refs = 0  # sleepy: radio on while > 0

    # --------------------------------------------------------- radio state
    def set_joined(self, joined: bool):
        (self.joined.set if joined else self.joined.clear)()
        self.update_radio()

    def update_radio(self):
        # Joining devices keep the radio on; joined sleepy devices only when awake
        self.radio.rx_enabled = not SLEEPY or not self.joined.is_set() or self.awake_refs > 0

    @asynccontextmanager
    async def radio_on(self):
        self.awake_refs += 1
        self.update_radio()
        try:
            yield
        finally:
            self.awake_refs -= 1
            self.update_radio()

    # ------------------------------------------------------------ keys
    @property
    def link_key(self) -> bytes:
        return bytes.fromhex(self.state["link_key"])

    @property
    def network_key(self) -> bytes | None:
        k = self.state.get("network_key")
        return bytes.fromhex(k) if k else None

    def aps_key(self, key_id: int, src64: int):
        if key_id == zb.KEY_ID_TRANSPORT:
            # current link key first; the install code key if the Trust Center lost ours (reset)
            return [zb.key_transport_key(self.link_key), zb.key_transport_key(self.ic_link_key)]
        if key_id == zb.KEY_ID_LOAD:
            return zb.key_load_key(self.link_key)
        if key_id == zb.KEY_ID_DATA:
            pending = self.state.get("pending_link_key")
            return bytes.fromhex(pending) if pending else self.link_key
        return None

    # ------------------------------------------------------------ transmit
    async def send_mac(self, f: zb.MacFrame) -> zb.MacFrame | None:
        f.dst_pan = self.radio.pan
        if f.src is None:
            f.src = self.radio.short
        async with self.radio_on():  # the ACK must be heard
            ack = await self.radio.send(f)
        if f.ack_req:
            if ack is None:
                self.lost_acks += 1
                if self.joined.is_set() and self.lost_acks >= PARENT_LOST_AFTER:
                    log.warning("parent lost (%d frames without MAC ACK): rejoining", self.lost_acks)
                    self.set_joined(False)
            else:
                self.lost_acks = 0
        return ack

    async def send_nwk(self, dst: int, aps: bytes, secure: bool = True, broadcast: bool = False):
        self.nwk_seq = (self.nwk_seq + 1) & 0xFF
        nf = zb.NwkFrame(zb.NWK_DATA, dst=dst, src=self.radio.short, seq=self.nwk_seq, payload=aps,
                         src64=self.ieee, discover_route=not broadcast, secure=secure)
        if secure:
            nf.counter, nf.sec_src64, nf.key_seq = self.nwk_counter.next(), self.ieee, self.state.get("key_seq", 0)
        mac_dst = zb.BROADCAST_ADDR if broadcast else self.state.get("parent", zb.NWK_COORDINATOR)
        return await self.send_mac(zb.MacFrame(zb.MAC_DATA, dst=mac_dst, ack_req=not broadcast,
                                               payload=nf.encode(self.network_key)))

    async def send_aps_cmd(self, payload: bytes, key_id: int | None = None, key: bytes | None = None):
        self.aps_seq = (self.aps_seq + 1) & 0xFF
        af = zb.ApsFrame(zb.APS_CMD, counter=self.aps_seq, payload=payload)
        if key is not None:
            af.secure, af.key_id, af.sec_counter, af.sec_src64 = True, key_id, self.aps_counter.next(), self.ieee
        await self.send_nwk(zb.NWK_COORDINATOR, af.encode(key))

    def next_aps_seq(self) -> int:
        self.aps_seq = (self.aps_seq + 1) & 0xFF
        return self.aps_seq

    async def data_request(self) -> bool:
        """MAC Data Request to the parent; returns the 'frame pending' bit of the ACK."""
        src_ext = self.radio.short in (zb.NWK_UNASSIGNED, zb.BROADCAST_ADDR)
        f = zb.MacFrame(zb.MAC_CMD, dst=self.state.get("parent", zb.NWK_COORDINATOR), ack_req=True,
                        src=self.ieee if src_ext else self.radio.short, src_ext=src_ext,
                        payload=bytes([zb.CMD_DATA_REQ]))
        ack = await self.send_mac(f)
        return bool(ack and ack.pending)

    async def poll_parent(self):
        """Sleepy device: Data Request, and keep the radio on while frames are pending."""
        if not SLEEPY:
            return
        for _ in range(8):
            async with self.radio_on():
                if not await self.data_request():
                    return
                await asyncio.sleep(RX_WINDOW_S)  # the parent sends the kept frame now

    # ---------------------------------------------------------------- join
    async def scan(self) -> zb.MacFrame | None:
        self.radio.pan, self.radio.short = zb.BROADCAST_PAN, zb.NWK_UNASSIGNED
        while not self.inbox.empty():
            self.inbox.get_nowait()
        await self.radio.send(zb.MacFrame(zb.MAC_CMD, dst_pan=zb.BROADCAST_PAN, dst=zb.BROADCAST_ADDR,
                                          payload=bytes([zb.CMD_BEACON_REQ])))
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                f = await asyncio.wait_for(self.inbox.get(), deadline - time.monotonic())
            except asyncio.TimeoutError:
                break
            if f.ftype == zb.MAC_BEACON and len(f.payload) >= 4 + 15:
                superframe = struct.unpack_from("<H", f.payload)[0]
                if superframe & 0x8000:  # association permit
                    return f
        return None

    async def wait_frame(self, accept, timeout: float):
        """Waits for a MAC frame accepted by 'accept' (sleepy: polls the parent)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if SLEEPY and self.inbox.empty():
                await self.data_request()
            try:
                f = await asyncio.wait_for(self.inbox.get(), 0.5 if SLEEPY else deadline - time.monotonic())
            except asyncio.TimeoutError:
                continue
            res = accept(f)
            if res is not None:
                return res
        return None

    async def associate(self) -> bool:
        beacon = await self.scan()
        if beacon is None:
            log.info("no network open to joining")
            return False
        epid = struct.unpack_from("<Q", beacon.payload, 4 + 3)[0]
        self.radio.pan = beacon.src_pan
        log.info("beacon: PAN 0x%04x, extended PAN ID %s -> Association Request", beacon.src_pan, zb.eui(epid))
        req = zb.MacFrame(zb.MAC_CMD, dst_pan=beacon.src_pan, dst=beacon.src, src_pan=zb.BROADCAST_PAN,
                          src=self.ieee, src_ext=True, ack_req=True, payload=bytes([zb.CMD_ASSOC_REQ, self.cap]))
        if await self.radio.send(req) is None:
            return False
        await asyncio.sleep(0.5)  # macResponseWaitTime, then poll for the (indirect) response

        def assoc_rsp(f):
            if f.ftype == zb.MAC_CMD and f.payload[:1] == bytes([zb.CMD_ASSOC_RSP]):
                return struct.unpack_from("<HB", f.payload, 1)
            return None

        rsp = None
        for _ in range(3):
            await self.data_request()
            rsp = await self.wait_frame(assoc_rsp, 1.0)
            if rsp:
                break
        if not rsp:
            return False
        short, status = rsp
        if status != 0:
            log.warning("association refused (status 0x%02x)", status)
            return False
        if self.state.get("epid") != epid:  # another network: its counters start again
            self.state.pop("parent_counter", None)
        self.radio.short = short
        self.state.update({"pan": beacon.src_pan, "epid": epid, "short": short, "parent": beacon.src})
        log.info("associated, NWK address 0x%04x; waiting for the network key from the Trust Center", short)
        return True

    def aps_command(self, f: zb.MacFrame, expect_cmd: int):
        """Accepts a NWK frame carrying an APS command 'expect_cmd' from the Trust Center."""
        if f.ftype != zb.MAC_DATA:
            return None
        try:
            nf = zb.NwkFrame.decode(f.payload, self.network_key)
            if nf.secure and not self.check_parent_counter(nf):
                return None
            af = zb.ApsFrame.decode(nf.payload, self.aps_key)
        except (zb.SecurityError, struct.error, IndexError) as exc:
            log.warning("frame dropped: %s", exc)
            return None
        if af.ftype != zb.APS_CMD or not af.payload or af.payload[0] != expect_cmd:
            return None
        return af

    async def secure_join(self) -> bool:
        if not await self.associate():
            return False
        # 3. network key, APS-encrypted with the key-transport key (link key)
        af = await self.wait_frame(lambda f: self.aps_command(f, zb.APS_TRANSPORT_KEY), 8)
        if af is None:
            log.warning("no Transport Key from the Trust Center (install code unknown?)")
            return False
        key_type, key, key_seq = struct.unpack_from("<B16sB", af.payload, 1)
        if key_type != zb.KEY_TYPE_NETWORK or af.key_id != zb.KEY_ID_TRANSPORT:
            return False
        if af.key_index == 1 and self.state["link_key_source"] != "install code":
            log.info("the Trust Center used the install code key (it was reset): link key update again")
            self.state["link_key"], self.state["link_key_source"] = self.ic_link_key.hex(), "install code"
        self.state.update({"network_key": key.hex(), "key_seq": key_seq})
        self.save()
        log.info("network key received (APS Transport Key, protected by the %s link key)",
                 self.state["link_key_source"])
        # 4. Device Announce
        await self.device_announce()
        # 5. Zigbee 3.0: replace the install code key by a unique TC link key
        if self.state["link_key_source"] == "install code":
            await self.update_link_key()
        return True

    async def device_announce(self):
        zdo = struct.pack("<BHQB", self.next_aps_seq(), self.radio.short, self.ieee, self.cap)
        aps = zb.ApsFrame(zb.APS_DATA, counter=self.aps_seq, delivery=zb.DELIVERY_BROADCAST, dst_ep=zb.EP_ZDO,
                          cluster=zb.ZDO_DEVICE_ANNOUNCE, profile=zb.PROFILE_ZDO, src_ep=zb.EP_ZDO, payload=zdo)
        await self.send_nwk(zb.NWK_BCAST_RX_ON, aps.encode(), broadcast=True)

    async def update_link_key(self):
        await self.send_aps_cmd(bytes([zb.APS_REQUEST_KEY, zb.KEY_TYPE_TC_LINK]), zb.KEY_ID_DATA, self.link_key)
        af = await self.wait_frame(lambda f: self.aps_command(f, zb.APS_TRANSPORT_KEY), 8)
        if af is None or af.key_id != zb.KEY_ID_LOAD:
            log.warning("no new TC link key received, keeping the install code key")
            return
        _, key_type, new_key = struct.unpack_from("<BB16s", af.payload)
        self.state["pending_link_key"] = new_key.hex()
        verify = struct.pack("<BBQ16s", zb.APS_VERIFY_KEY, zb.KEY_TYPE_TC_LINK, self.ieee, zb.verify_key_hash(new_key))
        await self.send_aps_cmd(verify)  # NWK secured only, as the specification requires
        af = await self.wait_frame(lambda f: self.aps_command(f, zb.APS_CONFIRM_KEY), 8)
        if af is None or af.payload[1] != 0:
            log.warning("Verify Key failed, keeping the install code key")
            self.state.pop("pending_link_key", None)
            return
        self.state["link_key"] = self.state.pop("pending_link_key")
        self.state["link_key_source"] = "unique key from the Trust Center"
        self.save()
        log.info("unique TC link key installed (Request Key / Verify Key / Confirm Key)")

    async def join_loop(self):
        while True:
            if not self.joined.is_set():
                if self.state.get("network_key"):
                    log.info("rejoining the network (keys kept)")
                ok = await self.secure_join()
                if ok:
                    self.lost_acks = 0
                    self.set_joined(True)
                else:
                    await asyncio.sleep(3 + random.random() * 2)
                    continue
            await asyncio.sleep(1)

    # ------------------------------------------------------------- receive
    def check_parent_counter(self, nf: zb.NwkFrame) -> bool:
        last = self.state.get("parent_counter", -1)
        if nf.sec_src64 == self.state.get("parent64") and nf.counter <= last:
            log.warning("frame dropped: coordinator frame counter %d <= %d (replay)", nf.counter, last)
            return False
        self.state["parent64"], self.state["parent_counter"] = nf.sec_src64, nf.counter
        return True

    async def rx_loop(self):
        while True:
            f = await self.radio.rx.get()
            if not self.joined.is_set():
                self.inbox.put_nowait(f)  # handled by the join procedure
                continue
            if f.ftype != zb.MAC_DATA:
                continue
            try:
                nf = zb.NwkFrame.decode(f.payload, self.network_key)
                if not nf.secure or nf.dst != self.radio.short or not self.check_parent_counter(nf):
                    continue
                af = zb.ApsFrame.decode(nf.payload, self.aps_key)
            except (zb.SecurityError, struct.error, IndexError) as exc:
                log.warning("frame dropped: %s", exc)
                continue
            if af.ftype != zb.APS_DATA:
                continue
            if af.ack_req:  # APS acknowledgement, end to end
                ack = zb.ApsFrame(zb.APS_ACK, counter=af.counter, dst_ep=af.src_ep, cluster=af.cluster,
                                  profile=af.profile, src_ep=af.dst_ep)
                await self.send_nwk(nf.src, ack.encode())
            if af.profile == zb.PROFILE_HA:
                await self.handle_zcl(nf.src, af)

    def attribute(self, cluster: int, attr: int):
        if cluster == zb.CLUSTER_BASIC:
            return {
                zb.ATTR_MANUFACTURER: (zb.T_CHAR_STRING, MANUFACTURER),
                zb.ATTR_MODEL: (zb.T_CHAR_STRING, MODEL),
                zb.ATTR_POWER_SOURCE: (zb.T_ENUM8, 0x01 if DEVICE_TYPE == "Router" else 0x03),  # mains / battery
            }.get(attr)
        m = zb.BY_CLUSTER.get(cluster)
        if m and m.attribute == attr:
            return m.zcl_type, self.sensor.raw(m)
        return None

    async def handle_zcl(self, src: int, af: zb.ApsFrame):
        seq, cmd, payload = zb.zcl_parse(af.payload)
        if cmd != zb.ZCL_READ:
            return
        records = []
        for a in struct.unpack(f"<{len(payload) // 2}H", payload):
            v = self.attribute(af.cluster, a)
            records.append((a, zb.ZCL_STATUS_SUCCESS, *v) if v else (a, zb.ZCL_UNSUPPORTED_ATTRIBUTE, 0, None))
        rsp = zb.zcl_frame(seq, zb.ZCL_READ_RSP, zb.read_rsp_payload(records), server_to_client=True)
        aps = zb.ApsFrame(zb.APS_DATA, counter=self.next_aps_seq(), cluster=af.cluster, payload=rsp)
        await self.send_nwk(src, aps.encode())
        log.info("answered Read Attributes on %s", zb.CLUSTER_NAMES.get(af.cluster, hex(af.cluster)))

    # -------------------------------------------------------------- report
    async def report(self):
        self.sensor.step()
        for m in zb.MEASURES:
            self.zcl_seq = (self.zcl_seq + 1) & 0xFF
            body = zb.report_payload([(m.attribute, m.zcl_type, self.sensor.raw(m, allow_invalid=True))])
            zcl = zb.zcl_frame(self.zcl_seq, zb.ZCL_REPORT, body, server_to_client=True)
            aps = zb.ApsFrame(zb.APS_DATA, counter=self.next_aps_seq(), cluster=m.cluster, payload=zcl)
            await self.send_nwk(zb.NWK_COORDINATOR, aps.encode())
        log.info("reported %s", {k: round(v, 2) for k, v in self.sensor.v.items()})

    async def activity_loop(self):
        next_report = 0.0
        while True:
            await self.joined.wait()
            now = time.monotonic()
            if now >= next_report:
                await self.report()
                next_report = now + REPORT_PERIOD * (random.uniform(0.9, 1.1) if not SLEEPY else 1)
            if SLEEPY:
                await self.poll_parent()  # wake-up: fetch what the parent kept for us
                await asyncio.sleep(min(POLL_PERIOD, max(0.0, next_report - time.monotonic())) or POLL_PERIOD)
            else:
                await asyncio.sleep(max(0.0, next_report - time.monotonic()))

    async def run(self):
        await self.radio.open()
        log.info("IEEE %s, link key from %s, %s", zb.eui(self.ieee), self.state["link_key_source"],
                 f"sleepy (Data Request every {POLL_PERIOD:.0f} s)" if SLEEPY else "radio always on")
        await asyncio.gather(self.rx_loop(), self.join_loop(), self.activity_loop())


if __name__ == "__main__":
    asyncio.run(Node().run())
