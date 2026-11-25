"""On-demand polling: one request format for every network.

    POST /api/nodes/{network}/{node_id}/poll  ->  {"id": ..., "state": "sent", ...}

States: sent (envoyée) -> pending (en attente) -> success (réussie) | expired (expirée)
                                                  | failed (échec, e.g. unknown node)

Network-specific delivery:
  thread  : cmd/thread/<eui64>/poll          -> CoAP GET by the border node
  zigbee  : zigbee2mqtt/<name>/get           -> ZCL Read Attributes by the coordinator
  lorawan : application/<app>/device/<eui>/command/down (FPort 10, 01 + token)
            -> queued by ChirpStack, delivered after the next uplink (class A),
               answered by an uplink on FPort 3 carrying the token

Timeouts (the platform has the final say, even if a gateway stays silent):
  thread 30 s (CoAP retransmissions ~21 s, SED polls its parent every 15 s)
  zigbee 30 s (the coordinator retries for 25 s while the device sleeps)
  lorawan 2 x emission period + 15 s (wait for the next uplink, then the answer)
"""

import asyncio
import base64
import json
import logging
import random
import struct
import uuid

log = logging.getLogger("polls")

TIMEOUT_S = {"thread": 30, "zigbee": 30}
GATEWAY_STATE = {"sent": "sent", "pending": "pending", "success": "success", "expired": "expired", "failed": "failed"}


class Polls:
    def __init__(self, db, emit):
        self.db = db
        self.emit = emit
        self.ingest = None  # set by main (MQTT publisher)

    def timeout_for(self, network, node) -> float:
        if network == "lorawan":
            period = node.get("period_s")
            return 2 * (period if period and period > 0 else 60) + 15
        return TIMEOUT_S[network]

    def request(self, network: str, node_id: str) -> dict:
        node = self.db.node(network, node_id)
        if node is None:
            raise LookupError(f"unknown node {network}/{node_id}")
        poll_id = uuid.uuid4().hex[:12]
        timeout = self.timeout_for(network, node)
        token = random.randint(1, 0xFFFF) if network == "lorawan" else None
        poll = self.db.create_poll(poll_id, network, node_id, timeout, token)

        if network == "thread":
            self.ingest.publish(f"cmd/thread/{node_id}/poll", {"request_id": poll_id})
        elif network == "zigbee":
            self.ingest.publish(f"zigbee2mqtt/{node['name']}/get", {"transaction": poll_id})
        elif network == "lorawan":
            app_id = (node.get("meta") or {}).get("application_id")
            if not app_id:
                with open("/secrets/lorawan_application_id") as f:
                    app_id = f.read().strip()
            down = {"devEui": node_id, "confirmed": False, "fPort": 10,
                    "data": base64.b64encode(bytes([1]) + struct.pack(">H", token)).decode()}
            self.ingest.publish(f"application/{app_id}/device/{node_id}/command/down", down)
            poll = self.db.update_poll(poll_id, "pending",
                                       note="queued by ChirpStack, waiting for the next uplink (class A)")
        log.info("poll %s -> %s/%s (timeout %.0f s)", poll_id, network, node_id, timeout)
        self.emit("poll", poll)
        return poll

    # ------------------------------------------------- updates from gateways
    def on_gateway_status(self, network, poll_id, state, data):
        """Thread border node / Zigbee coordinator report the progress."""
        if not poll_id or state not in GATEWAY_STATE:
            return
        current = self.db.poll(poll_id)
        if current is None or current["state"] not in ("sent", "pending"):
            return
        state = GATEWAY_STATE[state]
        if state == current["state"]:
            return
        result = data.get("data") if state == "success" else None
        if result and network == "thread":  # compact CoAP keys -> common model
            result = {"temperature": result.get("t"), "humidity": result.get("h"),
                      "pressure": result.get("p"), "battery": result.get("b")}
        note = data.get("reason")
        poll = self.db.update_poll(poll_id, state, result=result, note=note)
        if poll:
            self.emit("poll", poll)

    def on_lorawan_txack(self, dev_eui):
        if not dev_eui:
            return
        for p in self.db.open_polls_for_node("lorawan", dev_eui.lower()):
            poll = self.db.update_poll(p["id"], "pending", note="downlink sent in RX1/RX2 after the uplink")
            if poll:
                self.emit("poll", poll)

    def on_lorawan_answer(self, dev_eui, token, measurement):
        p = self.db.open_poll_by_token("lorawan", dev_eui, token)
        if p:
            result = {k: measurement.get(k) for k in ("temperature", "humidity", "pressure", "battery")}
            poll = self.db.update_poll(p["id"], "success", result=result, note=f"answer with token {token}")
            if poll:
                self.emit("poll", poll)

    # ------------------------------------------------------------ watchdog
    async def watchdog(self):
        while True:
            await asyncio.sleep(1)
            try:
                for poll in await asyncio.to_thread(self.db.expire_polls) or []:
                    log.info("poll %s expired (%s/%s)", poll["id"], poll["network"], poll["node_id"])
                    self.emit("poll", poll)
            except Exception:
                log.exception("watchdog")
