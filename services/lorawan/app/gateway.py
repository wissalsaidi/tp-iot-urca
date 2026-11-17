"""Simulated LoRaWAN gateway speaking the Semtech UDP packet-forwarder protocol.

Radio side : receives every uplink on the simulated radio, transmits downlinks.
Network side (UDP, port 1700 of the ChirpStack Gateway Bridge):
  PUSH_DATA  (0x00) rxpk uplinks + periodic stat   -> PUSH_ACK (0x01)
  PULL_DATA  (0x02) keep-alive, opens the downlink path -> PULL_ACK (0x04)
  PULL_RESP  (0x03) txpk downlink to transmit at "tmst" -> TX_ACK (0x05)

"tmst" is the concentrator's microsecond counter: the network server asks for a
downlink at uplink_tmst + 1 s (RX1) or + 2 s (RX2), the gateway must transmit it
exactly then, otherwise the class A device is no longer listening.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import socket
import struct
import time
from datetime import datetime, timezone

from radio import Radio

NAME = os.environ.get("GATEWAY_NAME", "lorawan-gw")
GW_EUI = bytes.fromhex(os.environ["GATEWAY_EUI"])
RADIO_IF = os.environ["RADIO_IF"]
BRIDGE = (os.environ.get("BRIDGE_HOST", "chirpstack-gateway-bridge"), int(os.environ.get("BRIDGE_PORT", "1700")))
RSSI_BASE = float(os.environ.get("RSSI_BASE", "-70"))

PUSH_DATA, PUSH_ACK, PULL_DATA, PULL_RESP, PULL_ACK, TX_ACK = 0, 1, 2, 3, 4, 5

logging.basicConfig(level="INFO", format=f"%(asctime)s {NAME} %(levelname)s: %(message)s")
log = logging.getLogger("gateway")


class Gateway(asyncio.DatagramProtocol):
    def __init__(self):
        self.t0 = time.monotonic()
        self.radio = Radio(RADIO_IF, NAME)
        self.stats = {"rxnb": 0, "rxok": 0, "rxfw": 0, "dwnb": 0, "txnb": 0}
        self.transport = None
        self.loop = asyncio.get_running_loop()

    def tmst(self, t: float | None = None) -> int:
        return int(((t or time.monotonic()) - self.t0) * 1e6) & 0xFFFFFFFF

    # ---------------------------------------------------------- UDP side
    def connection_made(self, transport):
        self.transport = transport

    def send_udp(self, ident: int, payload: dict | None = None, token: bytes | None = None):
        token = token or os.urandom(2)
        msg = bytes([2]) + token + bytes([ident]) + GW_EUI
        if payload is not None:
            msg += json.dumps(payload).encode()
        try:
            self.transport.sendto(msg, BRIDGE)
        except OSError as exc:  # bridge not resolvable yet: keep going
            log.warning("cannot reach the gateway bridge: %s", exc)

    def datagram_received(self, data: bytes, addr):
        if len(data) < 4:
            return
        ident = data[3]
        if ident == PULL_RESP:
            token = data[1:3]
            txpk = json.loads(data[4:])["txpk"]
            self.loop.create_task(self.transmit(txpk, token))

    async def transmit(self, txpk: dict, token: bytes):
        phy = base64.b64decode(txpk["data"])
        if txpk.get("imme"):
            delay = 0.0
        else:
            delay = ((txpk["tmst"] - self.tmst()) & 0xFFFFFFFF) / 1e6
            if delay > 10:  # already in the past (counter wrapped)
                log.warning("downlink too late, dropped")
                self.send_udp(TX_ACK, {"txpk_ack": {"error": "TOO_LATE"}}, token)
                return
        self.send_udp(TX_ACK, {"txpk_ack": {"error": "NONE"}}, token)
        await asyncio.sleep(delay)
        freq = int(round(float(txpk["freq"]) * 1e6))
        self.radio.send("down", phy, freq, txpk["datr"], gw=NAME)
        self.stats["dwnb"] += 1
        self.stats["txnb"] += 1
        log.info("downlink transmitted (%d bytes, %.3f MHz, %s, in %.2f s)", len(phy), freq / 1e6, txpk["datr"], delay)

    # -------------------------------------------------------- radio side
    def link_budget(self, src: str) -> tuple[float, float]:
        # Deterministic "distance" between this gateway and the node + fading
        h = hashlib.sha256((src + NAME).encode()).digest()[0]
        rssi = RSSI_BASE - (h % 40) + random.gauss(0, 2)
        snr = max(-15.0, min(12.0, (rssi + 120) / 6 + random.gauss(0, 1)))
        return round(rssi), round(snr, 1)

    async def uplink_loop(self):
        while True:
            frame = await self.radio.rx.get()
            if frame.get("dir") != "up":
                continue
            rssi, snr = self.link_budget(frame["src"])
            phy = frame["phy"]
            rxpk = {
                "tmst": self.tmst(frame["rx_time"]),
                "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "chan": [868_100_000, 868_300_000, 868_500_000].index(frame["freq"]) if frame["freq"] in (868_100_000, 868_300_000, 868_500_000) else 0,
                "rfch": 0,
                "freq": frame["freq"] / 1e6,
                "stat": 1,
                "modu": "LORA",
                "datr": frame["datr"],
                "codr": frame.get("codr", "4/5"),
                "rssi": rssi,
                "lsnr": snr,
                "size": len(phy),
                "data": base64.b64encode(phy).decode(),
            }
            self.stats["rxnb"] += 1
            self.stats["rxok"] += 1
            self.stats["rxfw"] += 1
            self.send_udp(PUSH_DATA, {"rxpk": [rxpk]})
            log.info("uplink forwarded (%d bytes, RSSI %d dBm, SNR %.1f dB)", len(phy), rssi, snr)

    async def keepalive_loop(self):
        while True:
            self.send_udp(PULL_DATA)
            await asyncio.sleep(5)

    async def stat_loop(self):
        while True:
            await asyncio.sleep(30)
            stat = {"time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S GMT"),
                    "ackr": 100.0, **self.stats}
            self.send_udp(PUSH_DATA, {"stat": stat})
            for k in self.stats:
                self.stats[k] = 0

    async def run(self):
        await self.radio.open()
        await self.loop.create_datagram_endpoint(lambda: self, local_addr=("0.0.0.0", 0), family=socket.AF_INET)
        log.info("gateway %s up, forwarding to %s:%d", GW_EUI.hex(), *BRIDGE)
        await asyncio.gather(self.uplink_loop(), self.keepalive_loop(), self.stat_loop())


async def main():
    await Gateway().run()


if __name__ == "__main__":
    asyncio.run(main())
