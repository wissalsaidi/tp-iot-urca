"""Minimal LoRaWAN 1.0.3 MAC layer (end-device side), from the specification.

Implemented: OTAA (Join Request / Join Accept), session key derivation,
FRMPayload encryption (AES-128 in counter mode), MIC (AES-CMAC), downlink
MIC check and decryption, frame counters, MAC commands answered in FOpts.
"""

import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.cmac import CMAC

MTYPE_JOIN_REQUEST = 0x00
MTYPE_JOIN_ACCEPT = 0x20
MTYPE_UNCONF_UP = 0x40
MTYPE_UNCONF_DOWN = 0x60
MTYPE_CONF_UP = 0x80
MTYPE_CONF_DOWN = 0xA0

UP, DOWN = 0, 1


def aes_encrypt(key: bytes, data: bytes) -> bytes:
    e = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return e.update(data) + e.finalize()


def cmac(key: bytes, msg: bytes) -> bytes:
    c = CMAC(algorithms.AES(key))
    c.update(msg)
    return c.finalize()


# ----------------------------------------------------------------- join
def join_request(app_key: bytes, join_eui: bytes, dev_eui: bytes, dev_nonce: int) -> bytes:
    """EUIs are given big-endian (as displayed) and sent little-endian."""
    mhdr = bytes([MTYPE_JOIN_REQUEST])
    body = join_eui[::-1] + dev_eui[::-1] + struct.pack("<H", dev_nonce)
    return mhdr + body + cmac(app_key, mhdr + body)[:4]


class JoinAccept:
    def __init__(self, app_key: bytes, phy: bytes, dev_nonce: int):
        if phy[0] & 0xE0 != MTYPE_JOIN_ACCEPT:
            raise ValueError("not a join accept")
        # The network server *decrypts* with AES, so the device *encrypts*.
        clear = aes_encrypt(app_key, phy[1:])
        if cmac(app_key, phy[:1] + clear[:-4])[:4] != clear[-4:]:
            raise ValueError("join accept MIC mismatch")
        self.app_nonce = clear[0:3]
        self.net_id = clear[3:6]
        self.dev_addr = clear[6:10]  # little-endian, as on air
        self.dl_settings = clear[10]
        self.rx_delay = clear[11] or 1
        nonce = struct.pack("<H", dev_nonce)
        pad = bytes(7)
        self.nwk_skey = aes_encrypt(app_key, b"\x01" + self.app_nonce + self.net_id + nonce + pad)
        self.app_skey = aes_encrypt(app_key, b"\x02" + self.app_nonce + self.net_id + nonce + pad)

    @property
    def dev_addr_hex(self) -> str:
        return self.dev_addr[::-1].hex()


# --------------------------------------------------------------- frames
def _crypt(key: bytes, dev_addr: bytes, fcnt: int, direction: int, data: bytes) -> bytes:
    stream = b""
    for i in range(1, (len(data) + 15) // 16 + 1):
        a = b"\x01" + bytes(4) + bytes([direction]) + dev_addr + struct.pack("<I", fcnt) + b"\x00" + bytes([i])
        stream += aes_encrypt(key, a)
    return bytes(x ^ y for x, y in zip(data, stream))


def _mic(nwk_skey: bytes, dev_addr: bytes, fcnt: int, direction: int, msg: bytes) -> bytes:
    b0 = b"\x49" + bytes(4) + bytes([direction]) + dev_addr + struct.pack("<I", fcnt) + b"\x00" + bytes([len(msg)])
    return cmac(nwk_skey, b0 + msg)[:4]


def data_up(session, fport: int, payload: bytes, fopts: bytes = b"", ack: bool = False, confirmed=False) -> bytes:
    fcnt = session.fcnt_up
    mhdr = bytes([MTYPE_CONF_UP if confirmed else MTYPE_UNCONF_UP])
    fctrl = (0x20 if ack else 0) | len(fopts)
    fhdr = session.dev_addr + bytes([fctrl]) + struct.pack("<H", fcnt & 0xFFFF) + fopts
    key = session.app_skey if fport > 0 else session.nwk_skey
    msg = mhdr + fhdr + bytes([fport]) + _crypt(key, session.dev_addr, fcnt, UP, payload)
    return msg + _mic(session.nwk_skey, session.dev_addr, fcnt, UP, msg)


class Downlink:
    def __init__(self, session, phy: bytes):
        self.mtype = phy[0] & 0xE0
        if self.mtype not in (MTYPE_UNCONF_DOWN, MTYPE_CONF_DOWN):
            raise ValueError("not a data downlink")
        self.dev_addr = phy[1:5]
        if self.dev_addr != session.dev_addr:
            raise LookupError("other device")
        fctrl = phy[5]
        fcnt16 = struct.unpack("<H", phy[6:8])[0]
        nopts = fctrl & 0x0F
        self.fopts = phy[8 : 8 + nopts]
        rest = phy[8 + nopts : -4]
        # Rebuild the 32-bit counter from its 16 low bits
        fcnt = (session.fcnt_down & 0xFFFF0000) | fcnt16
        if fcnt < session.fcnt_down:
            fcnt += 0x10000
        if _mic(session.nwk_skey, self.dev_addr, fcnt, DOWN, phy[:-4]) != phy[-4:]:
            raise ValueError("downlink MIC mismatch")
        self.fcnt = fcnt
        self.ack = bool(fctrl & 0x20)
        self.fport = rest[0] if rest else None
        frm = rest[1:]
        if self.fport is not None and frm:
            key = session.app_skey if self.fport > 0 else session.nwk_skey
            frm = _crypt(key, self.dev_addr, fcnt, DOWN, frm)
        self.payload = frm
        self.confirmed = self.mtype == MTYPE_CONF_DOWN


# --------------------------------------------------------- MAC commands
# CID: (request payload length, answer bytes) -- answers accept everything.
MAC_COMMANDS = {
    0x02: (2, None),  # LinkCheckAns (answer to our request): nothing to send
    0x03: (4, b"\x03\x07"),  # LinkADRReq -> LinkADRAns (power, DR, channel mask OK)
    0x04: (1, b"\x04"),  # DutyCycleReq -> DutyCycleAns
    0x05: (4, b"\x05\x07"),  # RXParamSetupReq -> RXParamSetupAns
    0x06: (0, None),  # DevStatusReq -> DevStatusAns (built dynamically)
    0x07: (5, b"\x07\x03"),  # NewChannelReq -> NewChannelAns
    0x08: (1, b"\x08"),  # RXTimingSetupReq -> RXTimingSetupAns
    0x09: (1, b"\x09"),  # TxParamSetupReq -> TxParamSetupAns
    0x0A: (4, b"\x0a\x03"),  # DlChannelReq -> DlChannelAns
    0x0D: (5, None),  # DeviceTimeAns
}


def mac_answers(commands: bytes, battery_pct: float) -> tuple[bytes, list[str]]:
    out, seen, i = b"", [], 0
    while i < len(commands):
        cid = commands[i]
        if cid not in MAC_COMMANDS:
            seen.append(f"unknown 0x{cid:02x}")
            break
        size, answer = MAC_COMMANDS[cid]
        seen.append(f"0x{cid:02x}")
        if cid == 0x06:  # battery 1..254, margin (SNR) 6 bits
            answer = bytes([0x06, max(1, min(254, int(battery_pct * 2.54))), 10])
        if answer:
            out += answer
        i += 1 + size
    return out[:15], seen
