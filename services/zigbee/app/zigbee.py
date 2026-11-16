"""Simplified Zigbee stack shared by the coordinator and the nodes.

Radio (simulated PHY): UDP multicast on the "zigbee-radio" Docker network.
A datagram is  [PHY: 1 byte link budget] + [NWK header] + [encrypted APS+ZCL].

NWK header (17 bytes, sent in clear, authenticated by the MIC):
    frame type (1) | dst NWK addr (2) | src NWK addr (2) | src IEEE addr (8) | frame counter (4)

Security: AES-128-CCM with a 4-byte MIC (Zigbee security level 5, "ENC-MIC-32"),
nonce = src IEEE (8) + frame counter (4) + security control (1). The frame
counter must increase: the coordinator rejects replays and duplicates.

APS (5 bytes): endpoint (1) | cluster id (2) | profile id (2, 0x0104 Home Automation)
ZCL: frame control (1) | transaction sequence number (1) | command id (1) | payload
"""

import asyncio
import json
import logging
import os
import socket
import struct
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESCCM

log = logging.getLogger("zigbee")

GROUP = "224.0.0.117"
PORT = 9100

FT_DATA, FT_JOIN_REQ, FT_JOIN_RSP = 0x01, 0x02, 0x03
NWK_COORDINATOR, NWK_BROADCAST, NWK_UNASSIGNED = 0x0000, 0xFFFF, 0xFFFE
PROFILE_HA = 0x0104
ENDPOINT = 1
SEC_CONTROL = 0x05  # security level 5: encryption + 32-bit MIC

HDR = struct.Struct("<BHH8sI")
APS = struct.Struct("<BHH")

# ZCL general commands
ZCL_READ, ZCL_READ_RSP, ZCL_REPORT = 0x00, 0x01, 0x0A
ZCL_STATUS_SUCCESS, ZCL_UNSUPPORTED_ATTRIBUTE = 0x00, 0x86

# ZCL data types used here
T_UINT8, T_UINT16, T_INT16, T_CHAR_STRING = 0x20, 0x21, 0x29, 0x42
TYPE_FMT = {T_UINT8: "<B", T_UINT16: "<H", T_INT16: "<h"}


@dataclass(frozen=True)
class Measure:
    name: str
    cluster: int
    attribute: int
    zcl_type: int
    divisor: float  # physical value = raw / divisor


# Standard ZCL clusters (Zigbee Cluster Library spec, chapters 3 and 4)
MEASURES = [
    Measure("temperature", 0x0402, 0x0000, T_INT16, 100),  # MeasuredValue, 0.01 °C
    Measure("humidity", 0x0405, 0x0000, T_UINT16, 100),  # MeasuredValue, 0.01 %RH
    Measure("pressure", 0x0403, 0x0000, T_INT16, 1),  # MeasuredValue, 0.1 kPa = 1 hPa
    Measure("battery", 0x0001, 0x0021, T_UINT8, 2),  # BatteryPercentageRemaining, 0.5 %
]
BY_CLUSTER = {m.cluster: m for m in MEASURES}
CLUSTER_NAMES = {
    0x0000: "genBasic",
    0x0001: "genPowerCfg",
    0x0402: "msTemperatureMeasurement",
    0x0403: "msPressureMeasurement",
    0x0405: "msRelativeHumidity",
}


def to_raw(m: Measure, value: float) -> int:
    lo, hi = {T_UINT8: (0, 0xFF), T_UINT16: (0, 0xFFFF), T_INT16: (-0x8000, 0x7FFF)}[m.zcl_type]
    return max(lo, min(hi, round(value * m.divisor)))


def from_raw(m: Measure, raw: int) -> float:
    v = raw / m.divisor
    return round(v, 2) if m.divisor != 1 else v


# ---------------------------------------------------------------- ZCL codec
def zcl_frame(seq: int, cmd: int, payload: bytes, server_to_client: bool) -> bytes:
    # frame control: profile-wide command, direction bit, disable default response
    fc = 0x00 | (0x08 if server_to_client else 0x00) | 0x10
    return bytes([fc, seq & 0xFF, cmd]) + payload


def zcl_parse(data: bytes) -> tuple[int, int, bytes]:
    fc, seq, cmd = data[0], data[1], data[2]
    if fc & 0x04:  # manufacturer specific: skip the 2-byte code
        return seq, data[5], data[6:]
    return seq, cmd, data[3:]


def encode_value(zcl_type: int, value) -> bytes:
    if zcl_type == T_CHAR_STRING:
        b = str(value).encode()[:255]
        return bytes([len(b)]) + b
    return struct.pack(TYPE_FMT[zcl_type], value)


def decode_value(zcl_type: int, data: bytes, off: int):
    if zcl_type == T_CHAR_STRING:
        n = data[off]
        return data[off + 1 : off + 1 + n].decode(errors="replace"), off + 1 + n
    fmt = TYPE_FMT[zcl_type]
    size = struct.calcsize(fmt)
    return struct.unpack_from(fmt, data, off)[0], off + size


def report_payload(attrs: list[tuple[int, int, object]]) -> bytes:
    return b"".join(struct.pack("<HB", a, t) + encode_value(t, v) for a, t, v in attrs)


def parse_report(payload: bytes) -> dict[int, object]:
    out, off = {}, 0
    while off < len(payload):
        attr, t = struct.unpack_from("<HB", payload, off)
        val, off = decode_value(t, payload, off + 3)
        out[attr] = val
    return out


def read_rsp_payload(records: list[tuple[int, int, int, object]]) -> bytes:
    out = b""
    for attr, status, t, v in records:
        out += struct.pack("<HB", attr, status)
        if status == ZCL_STATUS_SUCCESS:
            out += bytes([t]) + encode_value(t, v)
    return out


def parse_read_rsp(payload: bytes) -> dict[int, object]:
    out, off = {}, 0
    while off < len(payload):
        attr, status = struct.unpack_from("<HB", payload, off)
        off += 3
        if status != ZCL_STATUS_SUCCESS:
            continue
        t = payload[off]
        val, off = decode_value(t, payload, off + 1)
        out[attr] = val
    return out


# ------------------------------------------------------------ NWK + security
@dataclass
class Frame:
    ftype: int
    dst: int
    src: int
    ieee: bytes
    counter: int
    payload: bytes  # decrypted APS (+ZCL) or join payload
    link_budget: int = 0

    @property
    def ieee_hex(self) -> str:
        return "0x" + self.ieee.hex()


class Security:
    def __init__(self, key_hex: str):
        self.aes = AESCCM(bytes.fromhex(key_hex), tag_length=4)

    @staticmethod
    def nonce(ieee: bytes, counter: int) -> bytes:
        return ieee + struct.pack("<I", counter) + bytes([SEC_CONTROL])

    def seal(self, f: Frame) -> bytes:
        hdr = HDR.pack(f.ftype, f.dst, f.src, f.ieee, f.counter)
        return hdr + self.aes.encrypt(self.nonce(f.ieee, f.counter), f.payload, hdr)

    def open(self, data: bytes) -> Frame:
        hdr = data[: HDR.size]
        ftype, dst, src, ieee, counter = HDR.unpack(hdr)
        payload = self.aes.decrypt(self.nonce(ieee, counter), data[HDR.size :], hdr)
        return Frame(ftype, dst, src, ieee, counter, payload)


def aps(cluster: int, zcl: bytes) -> bytes:
    return APS.pack(ENDPOINT, cluster, PROFILE_HA) + zcl


def parse_aps(payload: bytes) -> tuple[int, int, bytes]:
    ep, cluster, profile = APS.unpack_from(payload)
    return ep, cluster, payload[APS.size :]


# ------------------------------------------------------------ simulated radio
class Radio(asyncio.DatagramProtocol):
    """Broadcast medium: every frame reaches every device on the network."""

    def __init__(self, local_ip: str, security: Security, own_ieee: bytes | None, link_budget: int = 200):
        self.local_ip = local_ip
        self.sec = security
        self.own_ieee = own_ieee
        self.link_budget = link_budget
        self.rx: asyncio.Queue[Frame] = asyncio.Queue()
        self.bad_mic = 0

    async def open(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        rx.bind((GROUP, PORT))
        rx.setsockopt(
            socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP) + socket.inet_aton(self.local_ip)
        )
        rx.setblocking(False)
        await asyncio.get_running_loop().create_datagram_endpoint(lambda: self, sock=rx)

        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.local_ip))
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
        self.tx.setblocking(False)

    def send(self, f: Frame):
        self.tx.sendto(bytes([self.link_budget]) + self.sec.seal(f), (GROUP, PORT))

    def datagram_received(self, data: bytes, addr):
        if len(data) < 1 + HDR.size + 4:
            return
        try:
            f = self.sec.open(data[1:])
        except Exception:  # wrong key, tampered frame or garbage
            self.bad_mic += 1
            log.warning("frame dropped: MIC check failed (from %s)", addr[0])
            return
        if self.own_ieee is not None and f.ieee == self.own_ieee:
            return
        f.link_budget = data[0]
        self.rx.put_nowait(f)


# ------------------------------------------------------------------- helpers
def read_secret(path: str) -> str:
    with open(path, encoding="ascii") as fh:
        return fh.read().strip()


def load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path: str, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)
