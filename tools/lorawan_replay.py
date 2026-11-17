"""Replay attack demo (scenario "rejeu d'une trame LoRaWAN").

Listens on the simulated LoRa radio, captures one genuine uplink of the target
node, waits, then transmits the exact same frame again. Both gateways forward
it; ChirpStack must reject it because its frame counter (FCnt) did not increase.

Run:  docker compose --profile test run --rm lorawan-replay  [node-name] [delay-s]
Then: docker compose logs chirpstack | grep -i "frame-counter"
"""

import asyncio
import base64
import json
import socket
import struct
import sys

sys.path.insert(0, "/app")
from radio import GROUP, PORT  # noqa: E402

TARGET = sys.argv[1] if len(sys.argv) > 1 else "lorawan-node-1"
DELAY = float(sys.argv[2]) if len(sys.argv) > 2 else 10
ME = socket.gethostbyname(socket.gethostname())


def main():
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    rx.bind((GROUP, PORT))
    rx.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP) + socket.inet_aton(ME))
    print(f"[attacker] listening to the radio for an uplink of {TARGET}...", flush=True)
    while True:
        frame = json.loads(rx.recv(4096))
        phy = base64.b64decode(frame["data"])
        if frame["dir"] == "up" and frame["src"] == TARGET and phy[0] & 0xE0 in (0x40, 0x80):
            break
    dev_addr = phy[1:5][::-1].hex()
    fcnt = struct.unpack("<H", phy[6:8])[0]
    print(f"[attacker] captured uplink DevAddr {dev_addr} FCnt {fcnt} ({len(phy)} bytes): {phy.hex()}", flush=True)
    print(f"[attacker] replaying the same frame in {DELAY:.0f} s", flush=True)
    import time
    time.sleep(DELAY)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ME))
    frame["src"] = "attacker"
    tx.sendto(json.dumps(frame).encode(), (GROUP, PORT))
    print("[attacker] replayed. ChirpStack should reject it (FCnt not increasing).", flush=True)


if __name__ == "__main__":
    main()
