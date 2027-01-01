import os
import sqlite3
import hashlib
import json
from contextvars import ContextVar
from contextlib import contextmanager
from pathlib import Path

DEFAULT_LEDGER_PATH = Path(__file__).parent / "substrate_ledger" / "keddeh_registrar.sqlite"
LEDGER_PATH = Path(os.environ.get("KEX_REGISTRAR_DB", str(DEFAULT_LEDGER_PATH))).expanduser()
SQLITE_BUSY_MS = int(os.environ.get("KEX_SQLITE_BUSY_MS", "5000"))


def _conn():
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(LEDGER_PATH, timeout=max(1.0, SQLITE_BUSY_MS / 1000.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_MS}")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


_READ_SNAPSHOT = ContextVar("kex_zone_read_snapshot", default=None)


@contextmanager
def read_snapshot():
    """One DNS answer observes one WAL snapshot, including zone selection and glue."""
    existing = _READ_SNAPSHOT.get()
    if existing is not None:
        yield
        return
    conn = _conn()
    token = _READ_SNAPSHOT.set(conn)
    try:
        conn.execute("BEGIN")
        yield
    finally:
        _READ_SNAPSHOT.reset(token)
        conn.close()


def _reader_conn():
    return _READ_SNAPSHOT.get() or _conn()


def _close_reader(conn):
    if conn is not _READ_SNAPSHOT.get():
        conn.close()


@contextmanager
def transaction():
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_registrar_db():
    with transaction() as conn:
        conn.executescript('''
        CREATE TABLE IF NOT EXISTS global_routing (
            domain TEXT PRIMARY KEY,
            ip_address TEXT NOT NULL,
            port INTEGER,
            owner_hash TEXT,
            status TEXT DEFAULT 'ACTIVE');
        CREATE TABLE IF NOT EXISTS commercial_licenses (
            license_id TEXT PRIMARY KEY,
            owner_email TEXT,
            auth_provider TEXT,
            tier TEXT,
            payment_status TEXT);
        CREATE TABLE IF NOT EXISTS zones (
            zone TEXT PRIMARY KEY,
            primary_ns TEXT NOT NULL,
            admin_rname TEXT NOT NULL,
            serial INTEGER NOT NULL,
            refresh INTEGER NOT NULL DEFAULT 3600,
            retry INTEGER NOT NULL DEFAULT 600,
            expire INTEGER NOT NULL DEFAULT 1209600,
            minimum INTEGER NOT NULL DEFAULT 300,
            owner_hash TEXT,
            status TEXT DEFAULT 'ACTIVE');
        CREATE TABLE IF NOT EXISTS zone_records (
            zone TEXT NOT NULL,
            name TEXT NOT NULL,
            rrtype TEXT NOT NULL,
            value TEXT NOT NULL,
            ttl INTEGER NOT NULL DEFAULT 300,
            priority INTEGER,
            status TEXT DEFAULT 'ACTIVE',
            PRIMARY KEY(zone,name,rrtype,value),
            FOREIGN KEY(zone) REFERENCES zones(zone) ON UPDATE CASCADE ON DELETE CASCADE);
        CREATE INDEX IF NOT EXISTS idx_zone_records_lookup
            ON zone_records(zone,name,rrtype,status);
        ''')
        for domain, ip, port in [
            ('os.keddeh', '127.0.0.1', 8081),
            ('api.keddeh', '127.0.0.1', 8081),
            ('market.keddeh', '127.0.0.1', 8082),
        ]:
            conn.execute(
                "INSERT OR IGNORE INTO global_routing(domain,ip_address,port) VALUES(?,?,?)",
                (domain, ip, port),
            )


def resolve_domain(domain: str):
    conn = _reader_conn()
    try:
        row = conn.execute(
            "SELECT ip_address FROM global_routing WHERE domain=? AND status='ACTIVE'",
            (domain.rstrip('.'),),
        ).fetchone()
        return row[0] if row else None
    finally:
        _close_reader(conn)


def register_domain(domain: str, ip: str, port: int, owner: str):
    with transaction() as conn:
        conn.execute(
            "INSERT INTO global_routing(domain,ip_address,port,owner_hash,status) VALUES(?,?,?,?, 'ACTIVE') "
            "ON CONFLICT(domain) DO UPDATE SET ip_address=excluded.ip_address,port=excluded.port,"
            "owner_hash=excluded.owner_hash,status='ACTIVE'",
            (domain.rstrip('.'), ip, port, owner),
        )
    return True


def register_zone(zone, primary_ns, admin_rname, serial, owner_hash):
    z = zone.rstrip('.')
    with transaction() as conn:
        current = conn.execute("SELECT serial FROM zones WHERE zone=?", (z,)).fetchone()
        requested = int(serial)
        if current and requested < int(current[0]):
            raise ValueError("ZONE_SERIAL_REGRESSION")
        conn.execute(
            '''INSERT INTO zones(zone,primary_ns,admin_rname,serial,owner_hash,status)
               VALUES(?,?,?,?,?,'ACTIVE')
               ON CONFLICT(zone) DO UPDATE SET primary_ns=excluded.primary_ns,
               admin_rname=excluded.admin_rname,serial=excluded.serial,
               owner_hash=excluded.owner_hash,status='ACTIVE' ''',
            (z, primary_ns.rstrip('.'), admin_rname.rstrip('.'), requested, owner_hash),
        )
    return True


def upsert_record(zone, name, rrtype, value, ttl=300, priority=None):
    z = zone.rstrip('.')
    n = name.rstrip('.')
    t = rrtype.upper()
    if int(ttl) <= 0:
        raise ValueError("TTL_MUST_BE_POSITIVE")
    value_out = value.rstrip('.') if t in {'NS', 'CNAME', 'MX'} else value
    with transaction() as conn:
        if not conn.execute("SELECT 1 FROM zones WHERE zone=? AND status='ACTIVE'", (z,)).fetchone():
            raise KeyError(f"ZONE_NOT_ACTIVE:{z}")
        conn.execute(
            '''INSERT INTO zone_records(zone,name,rrtype,value,ttl,priority,status)
               VALUES(?,?,?,?,?,?,'ACTIVE')
               ON CONFLICT(zone,name,rrtype,value) DO UPDATE SET
               ttl=excluded.ttl,priority=excluded.priority,status='ACTIVE' ''',
            (z, n, t, value_out, int(ttl), priority),
        )
    return True


def get_zone(zone):
    conn = _reader_conn()
    try:
        row = conn.execute(
            "SELECT zone,primary_ns,admin_rname,serial,refresh,retry,expire,minimum,owner_hash,status "
            "FROM zones WHERE zone=?",
            (zone.rstrip('.'),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        _close_reader(conn)


def _zone_candidates(qname):
    q = qname.rstrip('.')
    labels = q.split('.') if q else []
    return ['.'.join(labels[i:]) for i in range(len(labels))]


def find_zone(qname):
    candidates = _zone_candidates(qname)
    if not candidates:
        return None
    conn = _reader_conn()
    try:
        placeholders = ','.join('?' for _ in candidates)
        row = conn.execute(
            f"SELECT zone FROM zones WHERE status='ACTIVE' AND zone IN ({placeholders}) "
            "ORDER BY length(zone) DESC LIMIT 1",
            candidates,
        ).fetchone()
        return row[0] if row else None
    finally:
        _close_reader(conn)


def get_records(qname, rrtype, zone=None):
    """Return native rrtype rows from the selected zone (or longest match)."""
    q = qname.rstrip('.').lower()
    t = rrtype.upper()
    selected = zone.rstrip('.').lower() if zone is not None else find_zone(q)
    if selected is None:
        return []
    conn = _reader_conn()
    try:
        rows = conn.execute(
            "SELECT r.name,r.rrtype,r.value,r.ttl,r.priority FROM zone_records r "
            "JOIN zones z ON r.zone=z.zone WHERE r.zone=? AND r.name=? AND r.rrtype=? "
            "AND r.status='ACTIVE' AND z.status='ACTIVE' ORDER BY r.value",
            (selected, q, t),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        _close_reader(conn)


def find_delegation(zone, qname):
    """Find the first zone cut encountered walking from the selected parent."""
    zone, qname = zone.rstrip('.').lower(), qname.rstrip('.').lower()
    for candidate in reversed(_zone_candidates(qname)):
        if candidate != zone and candidate.endswith('.' + zone):
            records = get_records(candidate, 'NS', zone=zone)
            if records:
                return candidate, records
    return None, []


def name_exists(zone, qname):
    """An existing name includes empty nonterminals with active descendants."""
    q = qname.rstrip('.').lower()
    conn = _reader_conn()
    try:
        return conn.execute(
            "SELECT 1 FROM zone_records WHERE zone=? AND status='ACTIVE' "
            "AND (name=? OR substr(name, -(length(?) + 1))='.' || ?) LIMIT 1",
            (zone, q, q, q),
        ).fetchone() is not None
    finally:
        _close_reader(conn)


def database_health():
    conn = _conn()
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        zones = conn.execute("SELECT count(*) FROM zones WHERE status='ACTIVE'").fetchone()[0]
        records = conn.execute("SELECT count(*) FROM zone_records WHERE status='ACTIVE'").fetchone()[0]
        return {
            "database": str(LEDGER_PATH),
            "integrity": integrity,
            "active_zones": int(zones),
            "active_records": int(records),
        }
    finally:
        conn.close()


_ZONE_FIELDS = ("zone", "primary_ns", "admin_rname", "serial", "refresh", "retry", "expire", "minimum", "owner_hash", "status")
_RECORD_FIELDS = ("name", "rrtype", "value", "ttl", "priority", "status")
_ZONE_SNAPSHOT_SCHEMA = "kex.zone-snapshot.v1"


def _zone_canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _zone_digest(value):
    return hashlib.sha256(_zone_canonical(value)).hexdigest()


def _read_zone_state(conn, zone):
    z = conn.execute("SELECT " + ",".join(_ZONE_FIELDS) + " FROM zones WHERE zone=?", (zone,)).fetchone()
    if z is None:
        return None
    records = conn.execute("SELECT " + ",".join(_RECORD_FIELDS) + " FROM zone_records WHERE zone=? ORDER BY name,rrtype,value", (zone,)).fetchall()
    return {"zone": dict(z), "records": [dict(r) for r in records]}


def export_zone_snapshot(zone, prior_state_digest):
    """Read one consistent registrar state, without mutating source records."""
    with transaction() as conn:
        state = _read_zone_state(conn, zone.rstrip("."))
        if state is None or state["zone"]["status"] != "ACTIVE":
            raise ValueError("ZONE_NOT_ACTIVE")
        payload = {"schema": _ZONE_SNAPSHOT_SCHEMA, "prior_state_digest": prior_state_digest, "state": state}
        return {"payload": payload, "digest": _zone_digest(payload)}


def _validate_zone_state(state, zone, owner_hash):
    # Reuse the actual authority's encoder rather than creating a parallel RR parser.
    from kex_dns import TYPE, enc_name, enc_rdata
    if not isinstance(state, dict) or set(state) != {"zone", "records"}:
        raise ValueError("ZONE_SNAPSHOT_STATE_INVALID")
    z, records = state["zone"], state["records"]
    if (not isinstance(z, dict) or set(z) != set(_ZONE_FIELDS) or z["zone"] != zone or z["owner_hash"] != owner_hash or z["status"] != "ACTIVE"):
        raise ValueError("ZONE_OWNER_OR_CONTEXT_MISMATCH")
    if (any(not isinstance(z[k], str) or not z[k] for k in ("zone", "primary_ns", "admin_rname", "owner_hash")) or any(type(z[k]) is not int or not 0 <= z[k] <= 0xffffffff for k in ("serial", "refresh", "retry", "expire", "minimum")) or not isinstance(records, list)):
        raise ValueError("ZONE_SNAPSHOT_METADATA_INVALID")
    for name in (zone, z["primary_ns"], z["admin_rname"]):
        enc_name(name)
    keys = []
    active = [r for r in records if isinstance(r, dict) and r.get("status") == "ACTIVE"]
    for record in records:
        if (not isinstance(record, dict) or set(record) != set(_RECORD_FIELDS) or any(not isinstance(record[k], str) or not record[k] for k in ("name", "rrtype", "status")) or not isinstance(record["value"], str) or type(record["ttl"]) is not int or not 0 < record["ttl"] <= 0xffffffff or (record["priority"] is not None and type(record["priority"]) is not int)):
            raise ValueError("ZONE_SNAPSHOT_RECORD_INVALID")
        if record["name"] != zone and not record["name"].endswith("." + zone):
            raise ValueError("ZONE_SNAPSHOT_OUT_OF_ZONE")
        if record["rrtype"] not in TYPE or record["rrtype"] == "SOA":
            raise ValueError("ZONE_SNAPSHOT_UNSUPPORTED_RRTYPE")
        enc_name(record["name"])
        enc_rdata(record["rrtype"], record["value"], record["priority"])
        keys.append(tuple(record[k] for k in ("name", "rrtype", "value")))
    if keys != sorted(set(keys)):
        raise ValueError("ZONE_SNAPSHOT_RECORD_ORDER_OR_DUPLICATE")
    nameservers = {r["value"].rstrip(".").lower() for r in active if r["name"] == zone and r["rrtype"] == "NS"}
    if len(nameservers) < 2 or z["primary_ns"].rstrip(".").lower() not in nameservers:
        raise ValueError("ZONE_SNAPSHOT_AUTHORITY_INCOMPLETE")
    for ns in nameservers:
        if (ns == zone or ns.endswith("." + zone)) and not any(r["name"] == ns and r["rrtype"] in ("A", "AAAA") for r in active):
            raise ValueError("ZONE_SNAPSHOT_IN_BAILIWICK_ADDRESS_MISSING")



def apply_zone_snapshot(packet, *, expected_packet_digest, expected_zone, expected_owner_hash):
    """Apply an admitted snapshot atomically. Digest must come from trusted owner-authorised source admission, never the packet itself."""
    if not isinstance(packet, dict) or set(packet) != {"payload", "digest"}:
        raise ValueError("ZONE_SNAPSHOT_PACKET_INVALID")
    p = packet["payload"]
    if (not isinstance(p, dict) or set(p) != {"schema", "prior_state_digest", "state"} or p["schema"] != _ZONE_SNAPSHOT_SCHEMA or packet["digest"] != expected_packet_digest or _zone_digest(p) != expected_packet_digest):
        raise ValueError("ZONE_SNAPSHOT_DIGEST_MISMATCH")
    _validate_zone_state(p["state"], expected_zone, expected_owner_hash)
    state = p["state"]
    target_digest = _zone_digest(state)
    with transaction() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS zone_replica_receipts (
            zone TEXT NOT NULL, packet_digest TEXT NOT NULL, prior_state_digest TEXT,
            state_digest TEXT NOT NULL, serial INTEGER NOT NULL, packet TEXT NOT NULL,
            before_state TEXT, PRIMARY KEY(zone,packet_digest))""")
        current = _read_zone_state(conn, expected_zone)
        current_digest = _zone_digest(current) if current is not None else None
        if current is not None and (current["zone"]["owner_hash"] != expected_owner_hash or current["zone"]["status"] != "ACTIVE"):
            raise ValueError("ZONE_CURRENT_OWNER_OR_CONTEXT_MISMATCH")
        receipt = conn.execute("SELECT state_digest FROM zone_replica_receipts WHERE zone=? AND packet_digest=?", (expected_zone, expected_packet_digest)).fetchone()
        if receipt is not None:
            if receipt["state_digest"] != current_digest or current_digest != target_digest:
                raise ValueError("ZONE_SNAPSHOT_REPLAY_STALE")
            return {"status": "ALREADY_APPLIED", "state_digest": current_digest, "serial": state["zone"]["serial"]}
        if p["prior_state_digest"] != current_digest:
            raise ValueError("ZONE_SNAPSHOT_PRIOR_MISMATCH")
        if current is not None:
            old_serial, new_serial = current["zone"]["serial"], state["zone"]["serial"]
            delta = (new_serial - old_serial) & 0xffffffff
            if delta == 0 and current_digest != target_digest:
                raise ValueError("ZONE_SNAPSHOT_EQUAL_SERIAL_CONFLICT")
            if delta >= 0x80000000:
                raise ValueError("ZONE_SNAPSHOT_SERIAL_STALE_OR_AMBIGUOUS")
        z = state["zone"]
        assignments = ",".join(k + "=excluded." + k for k in _ZONE_FIELDS[1:])
        conn.execute("INSERT INTO zones(" + ",".join(_ZONE_FIELDS) + ") VALUES(" + ",".join("?" for _ in _ZONE_FIELDS) + ") ON CONFLICT(zone) DO UPDATE SET " + assignments, tuple(z[k] for k in _ZONE_FIELDS))
        conn.execute("DELETE FROM zone_records WHERE zone=?", (expected_zone,))
        conn.executemany("INSERT INTO zone_records(zone," + ",".join(_RECORD_FIELDS) + ") VALUES(" + ",".join("?" for _ in range(1 + len(_RECORD_FIELDS))) + ")", [(expected_zone, *[r[k] for k in _RECORD_FIELDS]) for r in state["records"]])
        observed = _read_zone_state(conn, expected_zone)
        if _zone_digest(observed) != target_digest:
            raise ValueError("ZONE_SNAPSHOT_READBACK_MISMATCH")
        conn.execute("INSERT INTO zone_replica_receipts VALUES(?,?,?,?,?,?,?)", (expected_zone, expected_packet_digest, current_digest, target_digest, z["serial"], _zone_canonical(packet).decode(), _zone_canonical(current).decode() if current is not None else None))
        return {"status": "APPLIED", "state_digest": target_digest, "serial": z["serial"]}


if __name__ == '__main__':
    init_registrar_db()
    print(database_health())
