"""Simulated LoRa radio channel: UDP multicast on the "lorawan-radio" network.

A radio frame is a small JSON object carrying the physical parameters
(frequency, data rate) and the LoRaWAN PHYPayload in base64. Every gateway and
every node of the network receives every frame, like on a shared radio channel.
"""

import asyncio
import base64
import json
import socket
import time

GROUP = "224.0.0.119"
PORT = 9300


class Radio(asyncio.DatagramProtocol):
    def __init__(self, local_ip: str, name: str):
        self.local_ip = local_ip
        self.name = name
        self.rx: asyncio.Queue[dict] = asyncio.Queue()

    async def open(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        rx.bind((GROUP, PORT))
        rx.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                      socket.inet_aton(GROUP) + socket.inet_aton(self.local_ip))
        rx.setblocking(False)
        await asyncio.get_running_loop().create_datagram_endpoint(lambda: self, sock=rx)
        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.local_ip))
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)

    def send(self, direction: str, phy: bytes, freq: int, datr: str, **extra):
        frame = {"dir": direction, "src": self.name, "freq": freq, "datr": datr, "codr": "4/5",
                 "data": base64.b64encode(phy).decode(), **extra}
        self.tx.sendto(json.dumps(frame).encode(), (GROUP, PORT))

    def datagram_received(self, data: bytes, addr):
        try:
            frame = json.loads(data)
            frame["phy"] = base64.b64decode(frame["data"])
        except (ValueError, KeyError):
            return
        frame["rx_time"] = time.monotonic()
        self.rx.put_nowait(frame)
