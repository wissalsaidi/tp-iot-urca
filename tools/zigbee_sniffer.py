"""Zigbee radio sniffer and replay attack demo (an attacker within radio range).

Capture (pcap for Wireshark, link type IEEE 802.15.4 with FCS):
    docker compose --profile test run --rm zigbee-sniffer [seconds]     -> ./captures/zigbee.pcap
  Wireshark decodes 802.15.4 / Zigbee NWK / APS / ZCL; to decrypt, enter the keys printed by
    docker compose exec zigbee-coordinator python /app/coordinator.py --wireshark-keys
  in Edit > Preferences > Protocols > ZigBee > Pre-configured Keys.

Replay / tampering:
    docker compose --profile test run --rm zigbee-sniffer replay zigbee-router-1 [delay]
  captures the next secured frame of the device, sends it again unchanged after
  'delay' seconds (replay: rejected because of its frame counter), then a copy with
  one encrypted byte changed (rejected by the MIC). See: docker compose logs zigbee-coordinator
"""

import socket
import struct
import sys
import time

import zigbee as zb

PCAP = "/captures/zigbee.pcap"
LINKTYPE_IEEE802_15_4_WITHFCS = 195


def open_socket():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((zb.GROUP, zb.PORT))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(zb.GROUP) + socket.inet_aton("0.0.0.0"))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
    return s


def describe(raw: bytes) -> str:
    try:
        f = zb.MacFrame.decode(raw)
    except Exception:
        return "bad FCS"
    if f.ftype == zb.MAC_ACK:
        return f"MAC ACK seq {f.seq}" + (" (frame pending)" if f.pending else "")
    if f.ftype == zb.MAC_BEACON:
        return f"Beacon PAN 0x{f.src_pan:04x}"
    if f.ftype == zb.MAC_CMD:
        names = {zb.CMD_ASSOC_REQ: "Association Request", zb.CMD_ASSOC_RSP: "Association Response",
                 zb.CMD_DATA_REQ: "Data Request", zb.CMD_BEACON_REQ: "Beacon Request"}
        return f"MAC command: {names.get(f.payload[0], hex(f.payload[0]))}"
    try:
        nf = zb.NwkFrame.decode(f.payload, None)
        return f"NWK data 0x{nf.src:04x} -> 0x{nf.dst:04x}, not secured ({len(nf.payload)} bytes)"
    except zb.SecurityError:
        fc, dst, src = struct.unpack_from("<HHH", f.payload)
        off = 8 + (8 if fc & 0x800 else 0) + (8 if fc & 0x1000 else 0)
        counter, src64 = struct.unpack_from("<IQ", f.payload, off + 1)
        return (f"NWK data 0x{src:04x} -> 0x{dst:04x}, secured (AES-CCM*, frame counter {counter}, "
                f"source {zb.eui(src64)}): payload unreadable without the network key")


def capture(seconds: float):
    s = open_socket()
    s.settimeout(0.5)
    end = time.time() + seconds
    n = 0
    with open(PCAP, "wb") as out:
        out.write(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, LINKTYPE_IEEE802_15_4_WITHFCS))
        print(f"capturing the Zigbee channel {zb.CHANNEL} for {seconds:.0f} s...")
        while time.time() < end:
            try:
                data, _ = s.recvfrom(256)
            except socket.timeout:
                continue
            frame = data[1:]  # without the simulated link budget byte
            ts = time.time()
            out.write(struct.pack("<IIII", int(ts), int((ts % 1) * 1e6), len(frame), len(frame)) + frame)
            n += 1
            print(f"{time.strftime('%H:%M:%S')}  {describe(frame)}")
    print(f"{n} frames written to ./captures/zigbee.pcap")


def replay(name: str, delay: float):
    ieee = int(zb.read_device_file(f"/secrets/zigbee_{name}.dev")["ieee"], 16)
    s = open_socket()
    print(f"waiting for a secured frame from {name} ({zb.eui(ieee)})...")
    while True:
        data, _ = s.recvfrom(256)
        try:
            f = zb.MacFrame.decode(data[1:])
            if f.ftype != zb.MAC_DATA:
                continue
            fc = struct.unpack_from("<H", f.payload)[0]
            if not fc & 0x200:
                continue
            off = 8 + (8 if fc & 0x800 else 0) + (8 if fc & 0x1000 else 0)
            counter, src64 = struct.unpack_from("<IQ", f.payload, off + 1)
        except Exception:
            continue
        if src64 == ieee:
            break
    print(f"captured: NWK frame counter {counter}, {len(data) - 1} bytes")
    time.sleep(delay)
    s.sendto(data, (zb.GROUP, zb.PORT))
    print(f"replayed unchanged after {delay:.0f} s -> expected: 'dropped: frame counter {counter} <= ...'")
    time.sleep(1)
    # Tampered copy: one encrypted byte changed, FCS recomputed (passes the MAC check)
    body = bytearray(f.encode()[:-2])
    body[-3] ^= 0x01
    tampered = bytes(body) + struct.pack("<H", zb.fcs(bytes(body)))
    s.sendto(data[:1] + tampered, (zb.GROUP, zb.PORT))
    print("sent a copy with one encrypted byte changed -> expected: 'MIC check failed'")
    print("check: docker compose logs --since 1m zigbee-coordinator")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "replay":
        replay(args[1] if len(args) > 1 else "zigbee-router-1", float(args[2]) if len(args) > 2 else 5)
    else:
        capture(float(args[0]) if args else 60)
