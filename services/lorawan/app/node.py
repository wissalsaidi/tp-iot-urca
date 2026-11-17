"""Simulated LoRaWAN class A end device.

* OTAA join with its own AppKey (generated per node, never in Git).
* Periodic unconfirmed uplink on FPort 2 (7-byte binary measurement).
* Class A: the radio listens only in RX1 (+1 s) and RX2 (+2 s) after each
  uplink (+5 s / +6 s after a Join Request). A downlink arriving at any other
  time is lost.
* Poll: a downlink on FPort 10, payload 01 + 2-byte token. The node answers with
  an uplink on FPort 3 = token + measurement.
"""

import asyncio
import json
import logging
import os
import random
import struct
import time

import lorawan as lw
from radio import Radio

NAME = os.environ.get("NODE_NAME", "lorawan-node")
RADIO_IF = os.environ["RADIO_IF"]
PERIOD = float(os.environ.get("UPLINK_PERIOD", "30"))
INVALID_RATE = float(os.environ.get("INVALID_RATE", "0.03"))
KEY_FILE = f"/secrets/{NAME}.keys"
STATE_FILE = "/data/state.json"
CHANNELS = [868_100_000, 868_300_000, 868_500_000]
DATR = "SF7BW125"
JOIN_EUI = bytes(8)

FPORT_DATA, FPORT_POLL_RSP, FPORT_POLL_CMD = 2, 3, 10

logging.basicConfig(level="INFO", format=f"%(asctime)s {NAME} %(levelname)s: %(message)s")
log = logging.getLogger("node")


class Session:
    def __init__(self, ja: lw.JoinAccept):
        self.dev_addr = ja.dev_addr
        self.nwk_skey = ja.nwk_skey
        self.app_skey = ja.app_skey
        self.rx1_delay = ja.rx_delay
        self.fcnt_up = 0
        self.fcnt_down = 0


class Sensor:
    def __init__(self):
        self.t, self.h = random.uniform(5, 15), random.uniform(60, 85)  # outdoor sensor
        self.p, self.b = random.uniform(1000, 1020), random.uniform(60, 100)

    def step(self):
        self.t = min(max(self.t + random.gauss(0, 0.3), -30), 45)
        self.h = min(max(self.h + random.gauss(0, 0.8), 5), 99)
        self.p = min(max(self.p + random.gauss(0, 0.3), 950), 1050)
        self.b = max(self.b - random.uniform(0, 0.02), 1)

    def encode(self, allow_invalid=True) -> bytes:
        t, h, p, b = self.t, self.h, self.p, self.b
        if allow_invalid and random.random() < INVALID_RATE:
            which = random.choice("thpb")
            t, h, p, b = (85.0 if which == "t" else t, 130.0 if which == "h" else h,
                          1300.0 if which == "p" else p, 140 if which == "b" else b)
            log.info("injecting invalid value (%s)", which)
        # big-endian, as in the course codec example
        return struct.pack(">hHHB", round(t * 100), round(h * 100), round(p * 10), int(b))


class Node:
    def __init__(self):
        with open(KEY_FILE) as f:
            hexkeys = f.read().strip()
        self.dev_eui = bytes.fromhex(hexkeys[:16])
        self.app_key = bytes.fromhex(hexkeys[16:48])
        self.state = self._load()
        self.radio = Radio(RADIO_IF, NAME)
        self.sensor = Sensor()
        self.session: Session | None = None
        self.rx_windows: list[tuple[float, float]] = []
        self.pending_fopts = b""
        self.pending_ack = False
        self.poll_queue: asyncio.Queue[int] = asyncio.Queue()
        self.joined = asyncio.Event()

    def _load(self):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {"dev_nonce": random.randint(0, 1000)}

    def _save(self):
        with open(STATE_FILE + ".tmp", "w") as f:
            json.dump(self.state, f)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)

    # ----------------------------------------------------------- radio rx
    def open_windows(self, t0: float, first: float, second: float):
        # tolerance around RX1 / RX2 (network and scheduling jitter)
        self.rx_windows = [(t0 + first - 0.3, t0 + first + 0.6), (t0 + second - 0.3, t0 + second + 0.6)]

    def listening(self, t: float) -> bool:
        return any(a <= t <= b for a, b in self.rx_windows)

    async def rx_loop(self):
        while True:
            frame = await self.radio.rx.get()
            if frame.get("dir") != "down":
                continue
            phy = frame["phy"]
            mtype = phy[0] & 0xE0
            if mtype == lw.MTYPE_JOIN_ACCEPT and self.session is None and self.listening(frame["rx_time"]):
                try:
                    ja = lw.JoinAccept(self.app_key, phy, self.state["dev_nonce"])
                except ValueError:
                    continue  # join accept for another device
                self.session = Session(ja)
                log.info("JOINED: DevAddr %s (Join Accept received in RX window)", ja.dev_addr_hex)
                self.joined.set()
            elif mtype in (lw.MTYPE_UNCONF_DOWN, lw.MTYPE_CONF_DOWN) and self.session:
                try:
                    dl = lw.Downlink(self.session, phy)
                except LookupError:
                    continue
                except ValueError as exc:
                    log.warning("downlink rejected: %s", exc)
                    continue
                if not self.listening(frame["rx_time"]):
                    log.info("downlink for me lost: radio off (class A, outside RX1/RX2)")
                    continue
                self.handle_downlink(dl)

    def handle_downlink(self, dl: lw.Downlink):
        self.session.fcnt_down = dl.fcnt + 1
        mac = dl.fopts + (dl.payload if dl.fport == 0 else b"")
        if mac:
            answers, cids = lw.mac_answers(mac, self.sensor.b)
            self.pending_fopts = (self.pending_fopts + answers)[:15]
            log.info("MAC commands %s", cids)
        if dl.confirmed:
            self.pending_ack = True
        if dl.fport == FPORT_POLL_CMD and len(dl.payload) >= 3 and dl.payload[0] == 0x01:
            token = struct.unpack(">H", dl.payload[1:3])[0]
            log.info("POLL request received (token %d) in RX window", token)
            self.poll_queue.put_nowait(token)
        elif dl.fport and dl.fport > 0:
            log.info("downlink on FPort %d: %s", dl.fport, dl.payload.hex())

    # ------------------------------------------------------------- tx
    def transmit(self, phy: bytes, join=False):
        freq = random.choice(CHANNELS)
        self.radio.send("up", phy, freq, DATR)
        t0 = time.monotonic()
        if join:
            self.open_windows(t0, 5, 6)  # JOIN_ACCEPT_DELAY1/2
        else:
            d = self.session.rx1_delay
            self.open_windows(t0, d, d + 1)

    async def join(self):
        while self.session is None:
            self.state["dev_nonce"] = (self.state["dev_nonce"] + 1) & 0xFFFF  # never reused
            self._save()
            log.info("Join Request (DevEUI %s, DevNonce %d)", self.dev_eui.hex(), self.state["dev_nonce"])
            self.transmit(lw.join_request(self.app_key, JOIN_EUI, self.dev_eui, self.state["dev_nonce"]), join=True)
            try:
                await asyncio.wait_for(self.joined.wait(), 8)
            except asyncio.TimeoutError:
                wait = random.uniform(10, 20)
                log.info("no Join Accept (device not provisioned yet?), retry in %.0f s", wait)
                await asyncio.sleep(wait)

    def uplink(self, fport: int, payload: bytes):
        s = self.session
        phy = lw.data_up(s, fport, payload, fopts=self.pending_fopts, ack=self.pending_ack)
        self.pending_fopts, self.pending_ack = b"", False
        self.transmit(phy)
        log.info("uplink FCnt %d FPort %d payload %s", s.fcnt_up, fport, payload.hex())
        s.fcnt_up += 1

    async def run(self):
        await self.radio.open()
        asyncio.create_task(self.rx_loop())
        await self.join()
        next_periodic = time.monotonic() + 2
        while True:
            # Poll answers are sent right after the RX windows of the uplink
            # that delivered the request (class A), otherwise periodic uplink.
            timeout = max(0.0, next_periodic - time.monotonic())
            try:
                token = await asyncio.wait_for(self.poll_queue.get(), timeout)
                await asyncio.sleep(random.uniform(2.5, 3.5))  # after RX2, duty-cycle friendly
                self.sensor.step()
                self.uplink(FPORT_POLL_RSP, struct.pack(">H", token) + self.sensor.encode(allow_invalid=False))
            except asyncio.TimeoutError:
                self.sensor.step()
                self.uplink(FPORT_DATA, self.sensor.encode())
                next_periodic = time.monotonic() + PERIOD * random.uniform(0.9, 1.1)


if __name__ == "__main__":
    asyncio.run(Node().run())
