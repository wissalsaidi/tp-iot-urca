"""PostgreSQL storage: common data model for the three networks."""

import json
import logging
import os
import time

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

log = logging.getLogger("db")

SCHEMA = """
-- One row per device, whatever its network.
create table if not exists nodes (
    network          text        not null,          -- thread | zigbee | lorawan
    node_id          text        not null,          -- EUI-64 / IEEE address / DevEUI
    name             text,
    role             text,                          -- router, sed, EndDevice, classA...
    meta             jsonb       not null default '{}',
    first_seen       timestamptz not null default now(),
    last_seen        timestamptz,                   -- last valid measurement
    period_s         double precision,              -- estimated emission period (EWMA)
    last_values      jsonb,
    last_link        jsonb,
    primary key (network, node_id)
);

-- Valid, timestamped measurements (the history).
create table if not exists measurements (
    id           bigserial primary key,
    network      text             not null,
    node_id      text             not null,
    ts           timestamptz      not null,        -- reception time at the gateway / network server
    received_at  timestamptz      not null default now(),
    temperature  double precision not null,
    humidity     double precision not null,
    pressure     double precision not null,
    battery      double precision not null,
    rssi         double precision,
    snr          double precision,
    lqi          double precision,
    gateways     integer,
    source       text,                             -- push | poll
    dedup_key    text             not null,
    foreign key (network, node_id) references nodes (network, node_id)
);
create index if not exists measurements_node_ts on measurements (network, node_id, ts desc);
create index if not exists measurements_dedup on measurements (network, node_id, dedup_key, received_at desc);

-- Rejected messages (out of range, malformed): logged and counted.
create table if not exists rejections (
    id          bigserial primary key,
    at          timestamptz not null default now(),
    network     text,
    node_id     text,
    reason      text not null,
    payload     jsonb
);

-- Counters per network: received, rejected, deduplicated.
create table if not exists counters (
    network  text   not null,
    name     text   not null,
    value    bigint not null default 0,
    primary key (network, name)
);

-- On-demand polls.
create table if not exists polls (
    id           text primary key,
    network      text        not null,
    node_id      text        not null,
    requested_at timestamptz not null default now(),
    updated_at   timestamptz not null default now(),
    deadline     timestamptz not null,
    state        text        not null,               -- sent | pending | success | expired | failed
    token        integer,                            -- LoRaWAN: token echoed by the device
    history      jsonb       not null default '[]',
    result       jsonb
);
create index if not exists polls_open on polls (state) where state in ('sent', 'pending');

-- last message of any kind (even rejected): the node is alive
alter table nodes add column if not exists last_heard timestamptz;
-- repair periods corrupted by late deliveries before the out-of-order guard existed
update nodes set period_s = null where period_s <= 0;
"""


class Database:
    def __init__(self):
        password = open(os.environ["DB_PASSWORD_FILE"]).read().strip()
        conninfo = (f"host={os.environ.get('DB_HOST', 'platform-db')} dbname=platform "
                    f"user=platform password={password}")
        for attempt in range(60):
            try:
                with psycopg.connect(conninfo, autocommit=True) as c:
                    c.execute(SCHEMA)
                break
            except psycopg.OperationalError as exc:
                log.info("waiting for PostgreSQL (%s)", str(exc).strip()[:80])
                time.sleep(2)
        self.pool = ConnectionPool(conninfo, min_size=1, max_size=8, kwargs={"autocommit": True, "row_factory": dict_row})
        self.pool.wait()

    def q(self, sql, args=(), one=False):
        with self.pool.connection() as c:
            cur = c.execute(sql, args)
            if cur.description is None:
                return None
            return cur.fetchone() if one else cur.fetchall()

    # ------------------------------------------------------------ counters
    def incr(self, network: str, name: str):
        self.q("""insert into counters (network, name, value) values (%s, %s, 1)
                  on conflict (network, name) do update set value = counters.value + 1""", (network, name))

    def counters(self) -> dict:
        out = {}
        for r in self.q("select network, name, value from counters"):
            out.setdefault(r["network"], {})[r["name"]] = r["value"]
        return out

    # --------------------------------------------------------------- nodes
    def upsert_node(self, network, node_id, name=None, role=None, meta=None):
        self.q("""insert into nodes (network, node_id, name, role, meta) values (%s, %s, %s, %s, %s)
                  on conflict (network, node_id) do update set
                    name = coalesce(excluded.name, nodes.name),
                    role = coalesce(excluded.role, nodes.role),
                    meta = nodes.meta || excluded.meta""",
               (network, node_id, name, role, json.dumps(meta or {})))

    def touch(self, network, node_id):
        """The node sent something (valid or not): it is alive."""
        self.q("""insert into nodes (network, node_id, last_heard) values (%s, %s, now())
                  on conflict (network, node_id) do update set last_heard = now()""", (network, node_id))

    def node(self, network, node_id):
        return self.q("select * from nodes where network=%s and node_id=%s", (network, node_id), one=True)

    def nodes(self):
        return self.q("select * from nodes order by network, name nulls last, node_id")

    # -------------------------------------------------------- measurements
    def is_duplicate(self, network, node_id, dedup_key, window_s=600) -> bool:
        """Same key from the same node recently = the same message seen twice.
        A window (not a permanent unique key) because counters legitimately
        restart from 0 after a reboot or a LoRaWAN re-join."""
        return self.q("""select 1 from measurements where network=%s and node_id=%s and dedup_key=%s
                         and received_at > now() - make_interval(secs => %s) limit 1""",
                      (network, node_id, dedup_key, window_s), one=True) is not None

    def insert_measurement(self, m: dict) -> dict:
        row = self.q("""insert into measurements (network, node_id, ts, temperature, humidity, pressure, battery,
                          rssi, snr, lqi, gateways, source, dedup_key)
                        values (%(network)s, %(node_id)s, %(ts)s, %(temperature)s, %(humidity)s, %(pressure)s,
                          %(battery)s, %(rssi)s, %(snr)s, %(lqi)s, %(gateways)s, %(source)s, %(dedup_key)s)
                        returning id, ts, received_at""", m, one=True)
        values = {k: m[k] for k in ("temperature", "humidity", "pressure", "battery")}
        link = {k: m[k] for k in ("rssi", "snr", "lqi", "gateways") if m.get(k) is not None}
        # Emission period estimate (EWMA of the intervals), periodic messages only
        self.q("""update nodes set
                    period_s = case
                      when %(source)s <> 'push' or last_seen is null then period_s
                      -- older than the last measurement: a late delivery (QoS 1 queue
                      -- flushed after a pause), not a sample of the node's rhythm
                      when %(ts)s::timestamptz <= last_seen then period_s
                      when period_s is null or period_s <= 0 then extract(epoch from (%(ts)s::timestamptz - last_seen))
                      -- a gap longer than 2 periods is an outage, not the node's rhythm
                      when extract(epoch from (%(ts)s::timestamptz - last_seen)) > 2 * period_s then period_s
                      else 0.7 * period_s + 0.3 * extract(epoch from (%(ts)s::timestamptz - last_seen))
                    end,
                    last_seen = greatest(coalesce(last_seen, %(ts)s::timestamptz), %(ts)s::timestamptz),
                    last_values = %(values)s, last_link = %(link)s
                  where network = %(network)s and node_id = %(node_id)s""",
               {**m, "values": json.dumps(values), "link": json.dumps(link)})
        return row

    def history(self, network, node_id, limit=200):
        rows = self.q("""select ts, temperature, humidity, pressure, battery, rssi, snr, lqi, gateways, source
                         from measurements where network=%s and node_id=%s order by ts desc limit %s""",
                      (network, node_id, limit))
        return list(reversed(rows))

    # ---------------------------------------------------------- rejections
    def reject(self, network, node_id, reason, payload):
        self.q("insert into rejections (network, node_id, reason, payload) values (%s, %s, %s, %s)",
               (network, node_id, reason, json.dumps(payload, default=str)[:4000]))

    def rejections(self, limit=50):
        return self.q("select id, at, network, node_id, reason from rejections order by id desc limit %s", (limit,))

    # --------------------------------------------------------------- polls
    def create_poll(self, poll_id, network, node_id, timeout_s, token=None):
        return self.q("""insert into polls (id, network, node_id, deadline, state, token, history)
                         values (%s, %s, %s, now() + make_interval(secs => %s), 'sent', %s,
                                 jsonb_build_array(jsonb_build_object('state', 'sent', 'at', now())))
                         returning *""", (poll_id, network, node_id, timeout_s, token), one=True)

    def update_poll(self, poll_id, state, result=None, note=None, only_if_open=True):
        cond = "and state in ('sent', 'pending')" if only_if_open else ""
        return self.q(f"""update polls set state = %s, updated_at = now(),
                            result = coalesce(%s::jsonb, result),
                            history = history || jsonb_build_array(
                              jsonb_strip_nulls(jsonb_build_object('state', %s::text, 'at', now(), 'note', %s::text)))
                          where id = %s {cond} returning *""",
                      (state, json.dumps(result) if result is not None else None, state, note, poll_id), one=True)

    def poll(self, poll_id):
        return self.q("select * from polls where id=%s", (poll_id,), one=True)

    def open_poll_by_token(self, network, node_id, token):
        return self.q("""select * from polls where network=%s and node_id=%s and token=%s
                         and state in ('sent', 'pending') order by requested_at desc limit 1""",
                      (network, node_id, token), one=True)

    def open_polls_for_node(self, network, node_id):
        return self.q("""select * from polls where network=%s and node_id=%s and state in ('sent', 'pending')
                         order by requested_at""", (network, node_id))

    def open_polls(self, network, before=None):
        return self.q("""select * from polls where network=%s and state in ('sent', 'pending')
                         and (%s::timestamptz is null or requested_at < %s::timestamptz)
                         order by requested_at""", (network, before, before))

    def extend_poll(self, poll_id, timeout_s):
        """Request sent again: it gets a full delay again."""
        self.q("update polls set deadline = greatest(deadline, now() + make_interval(secs => %s)) where id = %s",
               (timeout_s, poll_id))

    def expire_polls(self):
        return self.q("""update polls set state = 'expired', updated_at = now(),
                           history = history || jsonb_build_array(jsonb_build_object('state', 'expired', 'at', now()))
                         where state in ('sent', 'pending') and deadline < now() returning *""")

    def recent_polls(self, limit=30):
        return self.q("select * from polls order by requested_at desc limit %s", (limit,))
