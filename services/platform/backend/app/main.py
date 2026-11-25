"""Supervision platform: FastAPI REST API + Server-Sent Events + React dashboard."""

import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

from .db import Database
from .ingest import Ingest
from .polls import Polls

logging.basicConfig(level="INFO", format="%(asctime)s platform %(name)s %(levelname)s: %(message)s")
log = logging.getLogger("main")

NETWORKS = ("thread", "zigbee", "lorawan")
NODE_ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,64}$")
DEFAULT_PERIOD_S = {"thread": 10, "zigbee": 20, "lorawan": 30}


# ----------------------------------------------------------- live events
class Broker:
    """Fan-out of events to every connected dashboard (one queue per client)."""

    def __init__(self):
        self.clients: set[asyncio.Queue] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    def emit(self, kind: str, data=None):
        """Thread safe: called from the MQTT thread."""
        if self.loop:
            self.loop.call_soon_threadsafe(self._fanout, kind, data)

    def _fanout(self, kind, data):
        msg = f"event: {kind}\ndata: {json.dumps(data, default=_json_default)}\n\n"
        for q in list(self.clients):
            if q.qsize() < 1000:  # slow client: drop rather than grow forever
                q.put_nowait(msg)


def _json_default(o):
    return o.isoformat() if hasattr(o, "isoformat") else str(o)


broker = Broker()
state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    broker.loop = asyncio.get_running_loop()
    db = await asyncio.to_thread(Database)
    polls = Polls(db, broker.emit)
    ingest = Ingest(db, broker.emit, polls)
    polls.ingest = ingest
    ingest.start()
    state.update(db=db, polls=polls, ingest=ingest)
    task = asyncio.create_task(polls.watchdog())
    log.info("platform started")
    yield
    task.cancel()
    ingest.client.loop_stop()


app = FastAPI(title="TP IoT - plateforme de supervision", version="1.0", lifespan=lifespan,
              description="Supervision de capteurs Thread, Zigbee et LoRaWAN (Master 2 DAS, URCA)")


def node_state(network: str, last_seen, period_s):
    """online / late / lost from the age of the last measurement and the
    emission period estimated for this node (each node has its own rhythm)."""
    period = period_s if period_s and period_s > 0 else DEFAULT_PERIOD_S[network]
    late_after = 2 * period + 5
    lost_after = 4 * period + 10
    if last_seen is None:
        return "lost", None, late_after, lost_after
    age = (datetime.now(timezone.utc) - last_seen).total_seconds()
    st = "online" if age <= late_after else "late" if age <= lost_after else "lost"
    return st, age, late_after, lost_after


def check(network: str, node_id: str):
    if network not in NETWORKS or not NODE_ID_RE.match(node_id):
        raise HTTPException(404, "unknown node")


# ------------------------------------------------------------------ API
@app.get("/api/health")
def health():
    return {"status": "ok", "time": datetime.now(timezone.utc)}


@app.get("/api/nodes")
def nodes():
    out = []
    for n in state["db"].nodes():
        # State from the last message heard (even rejected); values age from the last valid one
        st, age, late_after, lost_after = node_state(n["network"], n["last_heard"] or n["last_seen"], n["period_s"])
        out.append({**n, "state": st, "age_s": age, "late_after_s": late_after, "lost_after_s": lost_after})
    return out


@app.get("/api/nodes/{network}/{node_id}/history")
def history(network: str, node_id: str, limit: int = 200):
    check(network, node_id)
    return state["db"].history(network, node_id, max(1, min(limit, 2000)))


@app.post("/api/nodes/{network}/{node_id}/poll", status_code=202)
def poll(network: str, node_id: str):
    """Same request for every network; follow the state with GET /api/polls/{id}."""
    check(network, node_id)
    try:
        return state["polls"].request(network, node_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@app.get("/api/polls")
def polls(limit: int = 30):
    return state["db"].recent_polls(max(1, min(limit, 200)))


@app.get("/api/polls/{poll_id}")
def poll_status(poll_id: str):
    p = state["db"].poll(poll_id)
    if p is None:
        raise HTTPException(404, "unknown poll")
    return p


@app.get("/api/stats")
def stats():
    counters = state["db"].counters()
    total = {k: sum(c.get(k, 0) for c in counters.values()) for k in ("received", "rejected", "deduplicated")}
    return {"by_network": counters, "total": total, "gateways": state["ingest"].gateways,
            "gateway_roles": state["ingest"].gateway_roles}


@app.get("/api/rejections")
def rejections(limit: int = 50):
    return state["db"].rejections(max(1, min(limit, 500)))


@app.get("/api/events")
async def events(request: Request):
    """Server-Sent Events: the dashboard updates without reloading the page."""
    q: asyncio.Queue = asyncio.Queue()
    broker.clients.add(q)

    async def stream():
        try:
            yield "retry: 2000\nevent: hello\ndata: {}\n\n"
            while not await request.is_disconnected():
                try:
                    yield await asyncio.wait_for(q.get(), 15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            broker.clients.discard(q)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# React dashboard (built in the Docker image)
STATIC = os.environ.get("STATIC_DIR", "/app/static")
if os.path.isdir(STATIC):
    app.mount("/", StaticFiles(directory=STATIC, html=True), name="dashboard")
