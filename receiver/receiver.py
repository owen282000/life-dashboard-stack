"""Webhook receiver for Life Dashboard payloads.

POST /webhook/<label> (or /webhook for the label "default") takes one payload from the
Android or iPhone app. The receiver checks the size and the HMAC signature, writes the
payload to the ledger (a body it has seen before is answered as a duplicate), applies the
deletions it names and then upserts its records, all in one transaction. Records are keyed
on their uuid, day records (daily totals, screen time, activity rings) on type, install,
source, device and date, and bucketed series per time window. A write that is
older than the stored row on both sequence and build time is skipped, so a payload that
arrives late cannot undo a newer one.

On start it runs the SQL migrations in migrations/, rebuilds the dash views from
views.sql and the per-day rollup they read from records, and sets up the read-only
grafana_ro role (or, where its user may not manage roles, uses the one that exists:
roles.py). /health responds 503 until that is done. Then it prints a pairing QR code
for the apps, and GET /pair shows the same code to your own network (pairing.py). With
API_TOKEN set, GET /api/ is a read-only JSON API (api.py) that reads the dash views as
dash_ro. Dependencies stay small on purpose: the standard library's http.server plus
psycopg, and segno for the QR code.
"""

import hashlib
import hmac
import json
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import psycopg
from psycopg import sql

import api
import pairing
import roles

HERE = Path(__file__).resolve().parent
MIGRATIONS_DIR = HERE / "migrations"
VIEWS_FILE = HERE / "views.sql"

DB_DSN = os.environ.get("DATABASE_URL", "postgresql://lifedash:lifedash@db:5432/lifedash")
SECRET = os.environ.get("WEBHOOK_SECRET", "")
PORT = int(os.environ.get("PORT", "8080"))
TZ = os.environ.get("TZ", "") or "UTC"
GRAFANA_DB_PASSWORD = os.environ.get("GRAFANA_DB_PASSWORD", "") or "lifedash-ro"
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip()
PAIRING_LOG = pairing.is_on(os.environ.get("PAIRING_LOG"))
PAIRING_PAGE = pairing.is_on(os.environ.get("PAIRING_PAGE"))
PAIRING_TOKEN = os.environ.get("PAIRING_TOKEN", "").strip()
ALLOW_UNSIGNED = pairing.is_on(os.environ.get("ALLOW_UNSIGNED"), default=False)

MAX_BODY = 32 * 1024 * 1024
LABEL_RE = re.compile(r"^/webhook(?:/([a-z0-9_-]{1,32}))?$")
TOKEN_IN_PATH_RE = re.compile(r"([?&]token=)[^&\s\"]*")
MIGRATION_LOCK = 4_242_017  # pg_advisory_lock key, the same constant in every receiver
ROLLUP_LOCK = 4_242_018     # pg_advisory_xact_lock class, with hashtext(install) as the key
CONNECT_TIMEOUT = 5         # seconds, for the connection of every payload
SHUTDOWN_GRACE = 10         # seconds that requests in flight get to finish on SIGTERM

# The stack's version, as the answer to a signed payload names it. scripts/prepare-release.sh
# sets it, like VERSION in mcp/server.py.
VERSION = "1.3.1"

# The label the answer key is derived with, the same as the Life Dashboard integration for Home
# Assistant and both apps use (WebhookSigner.swift, WebhookSupport.kt).
RESPONSE_KEY_LABEL = b"life-dashboard-response-v1"

# Envelope keys that are never record arrays.
ENVELOPE_KEYS = {
    "timestamp", "app_version", "source", "sequence", "device", "app_filter", "test",
    "message", "backfill", "window_start", "window_end", "window_complete", "writeback",
    "deleted_records", "deletions_unavailable", "records_outside_window", "_diagnostics",
    "_resolutions",
}
# Types with one record per date and no uuid: the same date comes again with newer figures
# and replaces the stored day.
DAY_TYPES = {"daily_totals", "screen_time", "activity_rings"}
TIME_FIELDS = ("time", "end_time", "session_end_time")

READY = threading.Event()
STOP = threading.Event()


class InFlight:
    """Counts the requests being handled, so a shutdown can wait for them."""

    def __init__(self):
        self.count = 0
        self.cond = threading.Condition()

    def __enter__(self):
        with self.cond:
            self.count += 1

    def __exit__(self, *exc):
        with self.cond:
            self.count -= 1
            self.cond.notify_all()

    def wait_idle(self, timeout: float) -> bool:
        with self.cond:
            return self.cond.wait_for(lambda: self.count == 0, timeout)


IN_FLIGHT = InFlight()

# The ordering rule: an incoming write loses only when it is older on sequence (or has
# none) AND older on build time. It applies against the stored row and against the
# tombstone a deletion left.
UPSERT_SQL = """
INSERT INTO records AS r
    (type, ts, uuid, source_app, payload_source, data, install, seq, built_at, day, device, start_ts)
SELECT v.*
FROM (VALUES (%s::text, %s::timestamptz, %s::text, %s::text, %s::text, %s::jsonb, %s::text,
              %s::bigint, %s::timestamptz, %s::date, %s::text, %s::timestamptz))
     AS v (type, ts, uuid, source_app, payload_source, data, install, seq, built_at, day, device, start_ts)
WHERE NOT EXISTS (
    SELECT 1 FROM tombstones t
    WHERE t.type = v.type AND t.uuid IN (v.uuid, split_part(v.uuid, '#', 1))
      AND coalesce(v.seq < t.seq, true) AND coalesce(v.built_at < t.built_at, false))
ON CONFLICT (uuid) DO UPDATE SET
    type = EXCLUDED.type,
    ts = EXCLUDED.ts,
    source_app = EXCLUDED.source_app,
    payload_source = EXCLUDED.payload_source,
    data = EXCLUDED.data,
    install = EXCLUDED.install,
    seq = EXCLUDED.seq,
    built_at = EXCLUDED.built_at,
    day = EXCLUDED.day,
    device = EXCLUDED.device,
    start_ts = EXCLUDED.start_ts,
    received_at = now()
WHERE NOT (coalesce(EXCLUDED.seq < r.seq, true) AND coalesce(EXCLUDED.built_at < r.built_at, false))
"""

DELETE_SQL = """
DELETE FROM records r
WHERE r.type = %(type)s
  AND (r.uuid = %(uuid)s OR r.record_id = %(uuid)s)
  AND NOT (coalesce(%(seq)s::bigint < r.seq, true)
           AND coalesce(%(built_at)s::timestamptz < r.built_at, false))
RETURNING r.install, r.payload_source, r.type, r.source_app,
          CASE WHEN r.day IS NOT NULL THEN r.day ELSE dash.local_day(r.ts) END
"""

TOMBSTONE_SQL = """
INSERT INTO tombstones AS t (type, uuid, seq, built_at)
VALUES (%(type)s, %(uuid)s, %(seq)s, %(built_at)s)
ON CONFLICT (type, uuid) DO UPDATE SET
    seq = EXCLUDED.seq, built_at = EXCLUDED.built_at, deleted_at = now()
WHERE NOT (coalesce(EXCLUDED.seq < t.seq, true) AND coalesce(EXCLUDED.built_at < t.built_at, false))
"""


# The per-day rollup behind dash.data_sources and dash.data_types. A key is one install,
# payload source, type, writing app and local day; a day record keeps its own date and any
# other record is on the local day of its ts.
ROLLUP_KEY_SQL = """
SELECT install, payload_source, type, source_app,
       CASE WHEN day IS NOT NULL THEN day ELSE dash.local_day(ts) END
FROM records WHERE uuid = ANY(%s)
"""

ROLLUP_DELETE_SQL = """
DELETE FROM record_rollup_days d
USING unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::date[])
      AS k(install, payload_source, type, source_app, day)
WHERE d.install = k.install AND d.payload_source = k.payload_source
  AND d.type = k.type AND d.day = k.day
  AND d.source_app IS NOT DISTINCT FROM k.source_app
"""

ROLLUP_INSERT_DAY_SQL = """
INSERT INTO record_rollup_days
    (install, payload_source, type, source_app, day, records, first_time, last_time, last_received)
SELECT k.install, k.payload_source, k.type, k.source_app, k.day,
       x.records, x.first_time, x.last_time, x.last_received
FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::date[])
     AS k(install, payload_source, type, source_app, day)
CROSS JOIN LATERAL (
    SELECT count(*) AS records, min(r.ts) AS first_time, max(r.ts) AS last_time,
           max(r.received_at) AS last_received
    FROM records r
    WHERE r.type = k.type AND r.install = k.install AND r.day = k.day
      AND r.payload_source = k.payload_source
      AND r.source_app IS NOT DISTINCT FROM k.source_app
) x
WHERE x.records > 0
"""

ROLLUP_INSERT_TIME_SQL = """
INSERT INTO record_rollup_days
    (install, payload_source, type, source_app, day, records, first_time, last_time, last_received)
SELECT k.install, k.payload_source, k.type, k.source_app, k.day,
       x.records, x.first_time, x.last_time, x.last_received
FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::date[])
     AS k(install, payload_source, type, source_app, day)
CROSS JOIN LATERAL (
    SELECT count(*) AS records, min(r.ts) AS first_time, max(r.ts) AS last_time,
           max(r.received_at) AS last_received
    FROM records r
    WHERE r.type = k.type AND r.install = k.install
      AND r.ts >= dash.day_start(k.day) AND r.ts < dash.day_start(k.day + 1)
      AND r.payload_source = k.payload_source
      AND r.source_app IS NOT DISTINCT FROM k.source_app
) x
WHERE x.records > 0
"""

# Every start rebuilds this with the dash views, so a fresh database, a restored dump, a
# TZ change, records deleted by hand and what an older receiver stored without keeping the
# rollup are all exact again after one restart.
ROLLUP_REBUILD_SQL = """
TRUNCATE record_rollup_days;
INSERT INTO record_rollup_days
    (install, payload_source, type, source_app, day, records, first_time, last_time, last_received)
SELECT install, payload_source, type, source_app,
       coalesce(day, dash.local_day(ts)),
       count(*), min(ts), max(ts), max(received_at)
FROM records
GROUP BY 1, 2, 3, 4, 5
"""


ROLLUP_STATE_SQL = """
INSERT INTO rollup_state (id, tz) VALUES (true, %s)
ON CONFLICT (id) DO UPDATE SET tz = EXCLUDED.tz
"""


def _rebuild_rollups(conn, tz: str) -> None:
    conn.execute(ROLLUP_REBUILD_SQL)
    conn.execute(ROLLUP_STATE_SQL, (tz,))


def rebuild_rollups(conn, tz: str) -> None:
    """Rebuild the whole table from records, as every start does."""
    with conn.transaction():
        _rebuild_rollups(conn, tz)


def _key_order(key):
    install, payload_source, rtype, source_app, day = key
    return install, payload_source, rtype, source_app is not None, source_app or "", day


def refresh_rollup(cur, keys) -> None:
    """Recompute the rollup rows of the local days a payload touched.

    Upserts and deletions can move a record between days and writing apps, so the caller
    passes every key the payload may have added, changed or removed, old and new.

    Two payloads of one install can touch the same days at once. A transaction-level
    advisory lock on every install in the keys, taken in a fixed order, makes them take
    turns here, so each one deletes and counts the rows after the other committed, and the
    keys go in sorted order. Recounting from records keeps the counts exact where an
    ON CONFLICT update could not.
    """
    keys = sorted(keys, key=_key_order)
    hashes = cur.execute(
        "SELECT DISTINCT hashtext(i) FROM unnest(%s::text[]) AS i ORDER BY 1",
        (sorted({k[0] for k in keys}),),
    ).fetchall()
    for (key,) in hashes:
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (ROLLUP_LOCK, key))
    day_keys = [k for k in keys if k[2] in DAY_TYPES]
    time_keys = [k for k in keys if k[2] not in DAY_TYPES]
    for part, insert in ((day_keys, ROLLUP_INSERT_DAY_SQL), (time_keys, ROLLUP_INSERT_TIME_SQL)):
        if not part:
            continue
        columns = tuple(list(column) for column in zip(*part))
        cur.execute(ROLLUP_DELETE_SQL, columns)
        cur.execute(insert, columns)


BUCKET_SQL = """
INSERT INTO buckets AS b
    (install, type, payload_source, bucket_start, bucket_end, sample_count, avg, min, max, total,
     complete, sources, seq, built_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (install, type, payload_source, bucket_start) DO UPDATE SET
    bucket_end = CASE WHEN EXCLUDED.complete THEN EXCLUDED.bucket_end
                      ELSE greatest(b.bucket_end, EXCLUDED.bucket_end) END,
    sample_count = CASE WHEN EXCLUDED.complete THEN EXCLUDED.sample_count
                        ELSE coalesce(b.sample_count, 0) + coalesce(EXCLUDED.sample_count, 0) END,
    avg = CASE WHEN EXCLUDED.complete THEN EXCLUDED.avg
               WHEN b.avg IS NULL THEN EXCLUDED.avg
               WHEN EXCLUDED.avg IS NULL THEN b.avg
               WHEN coalesce(b.sample_count, 0) + coalesce(EXCLUDED.sample_count, 0) = 0
                    THEN (b.avg + EXCLUDED.avg) / 2
               ELSE (b.avg * coalesce(b.sample_count, 0) + EXCLUDED.avg * coalesce(EXCLUDED.sample_count, 0))
                    / (coalesce(b.sample_count, 0) + coalesce(EXCLUDED.sample_count, 0)) END,
    min = CASE WHEN EXCLUDED.complete THEN EXCLUDED.min ELSE least(b.min, EXCLUDED.min) END,
    max = CASE WHEN EXCLUDED.complete THEN EXCLUDED.max ELSE greatest(b.max, EXCLUDED.max) END,
    total = CASE WHEN EXCLUDED.complete THEN EXCLUDED.total
                 WHEN b.total IS NULL AND EXCLUDED.total IS NULL THEN NULL
                 ELSE coalesce(b.total, 0) + coalesce(EXCLUDED.total, 0) END,
    complete = EXCLUDED.complete,
    sources = CASE WHEN EXCLUDED.complete THEN EXCLUDED.sources
                   ELSE ARRAY(SELECT DISTINCT unnest(coalesce(b.sources, '{}') || coalesce(EXCLUDED.sources, '{}'))
                              ORDER BY 1) END,
    seq = CASE WHEN EXCLUDED.complete THEN EXCLUDED.seq ELSE greatest(b.seq, EXCLUDED.seq) END,
    built_at = CASE WHEN EXCLUDED.complete THEN EXCLUDED.built_at ELSE greatest(b.built_at, EXCLUDED.built_at) END,
    received_at = now()
WHERE NOT EXCLUDED.complete
   OR NOT (coalesce(EXCLUDED.seq < b.seq, true) AND coalesce(EXCLUDED.built_at < b.built_at, false))
"""

def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ parsing

_FRACTION_RE = re.compile(r"\.(\d+)")


def parse_time(value) -> datetime | None:
    """An ISO 8601 timestamp from the payload as an aware datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Python reads at most 6 fraction digits; the app sends up to 9.
    text = _FRACTION_RE.sub(lambda m: "." + m.group(1)[:6], text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def as_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def payload_kind(payload: dict, has_records: bool) -> str:
    if payload.get("test") is True:
        return "ping"
    if payload.get("source") == "screen_time":
        return "screen_time"
    if payload.get("backfill") is True:
        return "backfill"
    if has_records:
        return "sync"
    if any(k in payload for k in ("deleted_records", "deletions_unavailable", "records_outside_window")):
        return "deletion"
    return "ping"  # a heartbeat: writeback and nothing else


def build_rows(install: str, payload: dict, seq, built_at) -> tuple[list[tuple], list[tuple], int]:
    """The record rows and bucket rows of one payload, and how many objects were skipped."""
    if payload.get("test") is True:
        return [], [], 0
    payload_source = payload.get("source") if isinstance(payload.get("source"), str) else "unknown"
    device = payload.get("device") if isinstance(payload.get("device"), str) else ""
    app_filter = payload.get("app_filter") if isinstance(payload.get("app_filter"), str) else None
    rows, buckets, skipped = [], [], 0
    for rtype, value in payload.items():
        if rtype in ENVELOPE_KEYS or not isinstance(value, list):
            continue
        for record in value:
            if isinstance(record, dict) and "bucket_start" in record:
                row = bucket_row(rtype, install, payload_source, record, seq, built_at)
                target = buckets
            elif isinstance(record, dict):
                row = record_row(rtype, install, payload_source, device, app_filter, record, seq, built_at)
                target = rows
            else:
                row = None
            if row is None:
                skipped += 1
            else:
                target.append(row)
    return rows, buckets, skipped


def bucket_row(rtype, install, payload_source, bucket, seq, built_at):
    start, end = parse_time(bucket.get("bucket_start")), parse_time(bucket.get("bucket_end"))
    if start is None or end is None:
        return None
    count = bucket.get("sample_count")
    count = count if isinstance(count, int) and not isinstance(count, bool) else None
    sources = bucket.get("sources")
    sources = [x for x in sources if isinstance(x, str)] if isinstance(sources, list) else None
    return (
        install, rtype, payload_source, start, end, count,
        as_number(bucket.get("avg")), as_number(bucket.get("min")), as_number(bucket.get("max")),
        as_number(bucket.get("total")), bucket.get("complete") is True, sources, seq, built_at,
    )


def record_row(rtype, install, payload_source, device, app_filter, record, seq, built_at):
    day = None
    row_device = None
    if rtype in DAY_TYPES:
        day = parse_date(record.get("date"))
        if day is None:
            return None
        ts = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        dev = device if rtype == "screen_time" else ""
        uuid = f"{rtype}:{install}:{payload_source}:{dev}:{day.isoformat()}"
        if rtype == "screen_time":
            row_device = device
            if app_filter is not None:
                record = {**record, "_app_filter": app_filter}
    else:
        ts = None
        for field in TIME_FIELDS:
            ts = parse_time(record.get(field))
            if ts is not None:
                break
        if ts is None:
            return None
        uuid = record.get("uuid") if isinstance(record.get("uuid"), str) and record.get("uuid") else None
        if uuid is None:
            digest = hashlib.sha256(
                (install + "\0" + rtype + "\0" + json.dumps(record, sort_keys=True)).encode()
            ).hexdigest()
            uuid = f"synthetic-{digest[:32]}"
    start_ts = parse_time(record.get("start_time"))
    if start_ts is None:
        end = parse_time(record.get("session_end_time"))
        duration = as_number(record.get("duration_seconds"))
        if end is not None and duration is not None:
            start_ts = end - timedelta(seconds=duration)
    if start_ts is None:
        start_ts = ts
    source_app = record.get("source") if isinstance(record.get("source"), str) else None
    return (
        rtype, ts, uuid, source_app, payload_source,
        json.dumps(record, ensure_ascii=False).replace("\\u0000", ""),
        install, seq, built_at, day, row_device, start_ts,
    )


# ------------------------------------------------------------------ ingest

def ingest(dsn: str, install: str, body: bytes) -> tuple[int, dict]:
    """Store one payload in one transaction. Returns the HTTP status and response body."""
    try:
        payload = json.loads(body)
        text = body.decode("utf-8")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return 400, {"error": "invalid json"}
    if not isinstance(payload, dict):
        return 400, {"error": "payload must be a JSON object"}

    sha = hashlib.sha256(body).hexdigest()
    source = payload.get("source") if isinstance(payload.get("source"), str) else None
    device = payload.get("device") if isinstance(payload.get("device"), str) else None
    raw_seq = payload.get("sequence")
    seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
    built_at = parse_time(payload.get("timestamp"))
    app_version = payload.get("app_version") if isinstance(payload.get("app_version"), str) else None
    rows, buckets, skipped = build_rows(install, payload, seq, built_at)
    kind = payload_kind(payload, bool(rows) or bool(buckets) or skipped > 0)
    deletions = payload.get("deleted_records") if isinstance(payload.get("deleted_records"), list) else []
    deleted = 0

    # A short connect timeout: during a failover a request fails fast, and the app sends the
    # payload again, instead of holding the connection open.
    with psycopg.connect(dsn, connect_timeout=CONNECT_TIMEOUT) as conn:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO payloads (install, source, sequence, app_version, built_at, kind,
                                      record_count, body_sha256, body, device)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (body_sha256) DO NOTHING
                RETURNING id
                """,
                (install, source, seq, app_version, built_at, kind, len(rows) + len(buckets), sha,
                 text.replace("\\u0000", ""), device),
            )
            if cur.fetchone() is None:
                return 200, {"duplicate": True}
            if seq is not None:
                cur.execute(
                    "SELECT 1 FROM payloads WHERE install = %s AND source IS NOT DISTINCT FROM %s"
                    " AND sequence = %s AND body_sha256 <> %s LIMIT 1",
                    (install, source, seq, sha),
                )
                if cur.fetchone() is not None:
                    log(f"install {install}: sequence {seq} from {source} arrived before with"
                        " another body; applying this one as well")

            # Deletions first: the app never names a record as deleted and sends it in the
            # same payload, and a rewrite in a later payload must survive.
            touched = []
            for item in deletions:
                if not isinstance(item, dict):
                    continue
                dtype, duuid = item.get("type"), item.get("uuid")
                if not isinstance(dtype, str) or not isinstance(duuid, str) or not duuid:
                    continue
                params = {"type": dtype, "uuid": duuid, "seq": seq, "built_at": built_at}
                cur.execute(DELETE_SQL, params)
                deleted += cur.rowcount
                touched.extend(cur.fetchall())
                cur.execute(TOMBSTONE_SQL, params)

            if rows:
                # A revision can move a record to another day or writing app, so the rollup
                # needs the rows as they were before the upsert as well as as they are after.
                uuids = [row[2] for row in rows]
                cur.execute(ROLLUP_KEY_SQL, (uuids,))
                touched.extend(cur.fetchall())
                cur.executemany(UPSERT_SQL, rows)
                cur.execute(ROLLUP_KEY_SQL, (uuids,))
                touched.extend(cur.fetchall())
            if buckets:
                cur.executemany(BUCKET_SQL, buckets)
            if touched:
                refresh_rollup(cur, {tuple(key) for key in touched})
    if kind == "ping":
        return 200, {"stored": 0, "ping": True}
    return 200, {"stored": len(rows), "buckets": len(buckets), "deleted": deleted, "skipped": skipped}


# ------------------------------------------------------------------ the answer

def response_signature(secret: str, body: bytes) -> str:
    """The X-Signature of an answer: HMAC-SHA256 over its bytes, keyed with HMAC(secret, label).

    A key of its own, so a captured request can never be played back as an answer.
    """
    key = hmac.new(secret.encode(), RESPONSE_KEY_LABEL, hashlib.sha256).digest()
    return "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()


def confirmation(request_signature: str) -> dict:
    """What a signed payload that was taken gets added to its answer, as the integration does.

    The apps' pairing test reads `writeback.in_reply_to`, the request's own X-Signature, as
    proof that the receiver checked it with its own copy of the secret. `life_dashboard` names
    this receiver and announces no write-back protocol (no `writeback` number in it), so the
    apps read it as a receiver that sends no measurements back.
    """
    return {
        "life_dashboard": {"receiver": "life-dashboard-stack", "version": VERSION},
        "writeback": {"in_reply_to": request_signature},
    }


# ------------------------------------------------------------------ setup

class SetupError(Exception):
    pass


# A wrong password, a user that may not log in, or a database that doesn't exist won't fix
# itself by waiting. libpq reports a refused login without a SQLSTATE, so the server's
# message counts as well.
FATAL_SQLSTATES = {"28P01", "28000", "3D000"}
FATAL_MESSAGES = re.compile(
    r"password authentication failed|no pg_hba\.conf entry|is not permitted to log in"
    r"|(database|role) \"[^\"]*\" does not exist")


def wait_for_db(dsn: str, retries: int = 60, pause: float = 2) -> None:
    """Wait until the database accepts a connection; log each new reason it doesn't."""
    last = None
    for _ in range(retries):
        try:
            with psycopg.connect(dsn, connect_timeout=3):
                return
        except psycopg.OperationalError as exc:
            reason = str(exc).strip() or type(exc).__name__
            if exc.sqlstate in FATAL_SQLSTATES or FATAL_MESSAGES.search(reason):
                raise SetupError(f"the database refused the connection: {reason}") from exc
            if reason != last:
                log(f"waiting for the database: {reason}")
                last = reason
            time.sleep(pause)
    raise SetupError(f"database unreachable, giving up. The last error: {last}")


def check_timezone(conn, tz: str) -> None:
    found = conn.execute("SELECT 1 FROM pg_timezone_names WHERE name = %s", (tz,)).fetchone()
    if found is None:
        raise SetupError(
            f"TZ={tz!r} is not a time zone name Postgres knows. Set TZ to an IANA name "
            "such as Europe/Amsterdam, America/Los_Angeles or UTC."
        )


def migrate(conn) -> list[str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    done = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    applied = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
        if path.name in done:
            continue
        with conn.transaction():
            conn.execute(path.read_text())
            conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.name,))
        applied.append(path.name)
        log(f"applied migration {path.name}")
    return applied


def rebuild_views(conn, tz: str) -> None:
    text = VIEWS_FILE.read_text().replace("__TZ__", sql.Literal(tz).as_string(conn))
    with conn.transaction():
        conn.execute(text)
        # Same transaction as the views: readers see the old rollup with the old views and
        # the new one with the new views. Every start counts it again from records, so
        # whatever changed records without ingest, such as a DELETE by hand, a restore or
        # an older receiver after a rollback, is exact after a restart.
        _rebuild_rollups(conn, tz)


GRAFANA_RO_SETTINGS = {"statement_timeout": "30s", "default_transaction_read_only": "on"}


def setup_roles(conn, ro_password: str) -> None:
    """grafana_ro: created and given its password here, or managed elsewhere (roles.py)."""
    with conn.transaction():
        roles.ensure_login_role(conn, "grafana_ro", ro_password, GRAFANA_RO_SETTINGS, "GRAFANA_DB_PASSWORD")
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        conn.execute("GRANT USAGE ON SCHEMA dash, public TO grafana_ro")
        conn.execute("GRANT SELECT ON ALL TABLES IN SCHEMA dash TO grafana_ro")
        conn.execute("GRANT SELECT ON records TO grafana_ro")
        conn.execute("GRANT SELECT ON buckets TO grafana_ro")
        conn.execute("REVOKE ALL ON payloads, schema_migrations, tombstones FROM grafana_ro")


def setup_database(dsn: str, tz: str, ro_password: str) -> None:
    """Migrations, views and roles, under an advisory lock so two receivers never race."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        check_timezone(conn, tz)
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK,))
        try:
            migrate(conn)
            rebuild_views(conn, tz)
            setup_roles(conn, ro_password)
            api.setup_role(conn)
        except roles.RoleError as exc:
            raise SetupError(str(exc)) from exc
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK,))


# The passwords the read-only roles had as defaults before 1.2. An existing database keeps
# them; a new one starts only with passwords of its own.
DEFAULT_PASSWORDS = {"GRAFANA_DB_PASSWORD": "lifedash-ro", "DASH_DB_PASSWORD": "lifedash-dash-ro"}


def is_new_database(dsn: str) -> bool:
    """True while the receiver has never set this database up (no migration applied yet)."""
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        return conn.execute("SELECT to_regclass('public.schema_migrations')").fetchone()[0] is None


def new_install_problems(env, allow_unsigned: bool) -> list[str]:
    """What a new install must set before its first start. An existing database starts as before."""
    problems = []
    if not env.get("WEBHOOK_SECRET", "") and not allow_unsigned:
        problems.append("WEBHOOK_SECRET is empty. Set it to the output of openssl rand -hex 32, and enter "
                        "the same secret in the app (or pair with the QR code). To store unsigned "
                        "payloads anyway, set ALLOW_UNSIGNED=1.")
    for name, default in DEFAULT_PASSWORDS.items():
        # Absent means the roles are managed elsewhere (CloudNativePG); only a value counts.
        if name in env and (env[name] or default) == default:
            problems.append(f"{name} is the old default ({default}). Set it to a password of your own, "
                            "such as the output of openssl rand -hex 16.")
    return problems


def secret_warning(secret: str) -> str | None:
    if secret:
        return None
    line = "!" * 72
    return (
        f"{line}\n"
        "WARNING: WEBHOOK_SECRET is empty, so this receiver stores unsigned payloads from\n"
        "anyone who can reach it. Set WEBHOOK_SECRET, enter the same secret in the\n"
        "app as the HMAC signing secret, and restart the receiver.\n"
        f"{line}"
    )


# ------------------------------------------------------------------ HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "LifeDashboardReceiver"
    dsn = DB_DSN
    secret = SECRET
    public_url = PUBLIC_URL
    pairing_page = PAIRING_PAGE
    pairing_token = PAIRING_TOKEN
    api_token = api.API_TOKEN
    api_dsn = api.dsn(DB_DSN)

    def _reply(self, code: int, body: dict, headers: dict | None = None, sign: bool = False) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if sign:
            # Over the exact bytes that follow, as the apps check it.
            self.send_header("X-Signature", response_signature(self.secret, data))
        self.send_header("Content-Length", str(len(data)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        with IN_FLIGHT:
            self._get()

    def do_POST(self):  # noqa: N802
        with IN_FLIGHT:
            self._post()

    def _get(self):
        path, _, query = self.path.partition("?")
        if path == "/health":
            if READY.is_set():
                self._reply(200, {"status": "ok"})
            else:
                self._reply(503, {"status": "starting"})
        elif path == "/pair":
            self._pair_page(parse_qs(query))
        elif path.startswith("/api/"):
            if READY.is_set():
                self._reply(*api.handle(self.path, self.headers.get("Authorization"), self.api_token, self.api_dsn))
            else:
                self._reply(503, {"error": "starting"})
        else:
            self._reply(404, {"error": "not found"})

    def client_ip(self) -> str:
        return self.client_address[0]

    def _pair_page(self, params: dict) -> None:
        """The pairing code as a page. It holds the secret, so a refusal looks like any 404."""
        token = params.get("token", [None])[-1]
        if not self.pairing_page or not pairing.page_allowed(
                self.client_ip(), self.headers.keys(), token, self.pairing_token):
            self._reply(404, {"error": "not found"})
            return
        html = pairing.page_html(
            public_url=self.public_url, host_header=self.headers.get("Host"), secret=self.secret,
            label=params.get("label", [None])[-1],
            token=token if pairing.token_matches(token, self.pairing_token) else None,
        ).encode()
        self.send_response(200)
        for name, value in pairing.PAGE_HEADERS.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def _post(self):
        match = LABEL_RE.match(self.path.split("?", 1)[0])
        if match is None:
            self.close_connection = True
            self._reply(404, {"error": "not found"})
            return
        install = match.group(1) or "default"

        # The size comes first, from the header, before a byte of the body is read.
        raw_length = self.headers.get("Content-Length")
        if raw_length is None or not raw_length.strip().isdigit():
            self.close_connection = True
            self._reply(411, {"error": "Content-Length required"})
            return
        length = int(raw_length)
        if length > MAX_BODY:
            self.close_connection = True
            self._reply(413, {"error": f"payload over {MAX_BODY} bytes"})
            return
        body = self.rfile.read(length)

        provided = ""
        if self.secret:
            expected = "sha256=" + hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
            provided = self.headers.get("X-Signature", "")
            if not hmac.compare_digest(expected.encode(), provided.encode()):
                self._reply(401, {"error": "invalid signature"})
                return

        if not READY.is_set():
            self._reply(503, {"error": "starting"})
            return

        try:
            code, reply = ingest(self.dsn, install, body)
        except Exception as exc:  # noqa: BLE001
            log(f"store failed for install {install}: {exc}")
            code, reply = 500, {"error": "storage failure"}
        # A payload it took, signed with the secret: answered as the integration answers, so
        # the apps' pairing test sees the receiver confirm it. Unsigned, with no secret set,
        # there is nothing to confirm with.
        confirmed = code == 200 and bool(self.secret)
        if confirmed:
            reply = {**reply, **confirmation(provided)}
        self._reply(code, reply, sign=confirmed)

    def log_message(self, fmt, *args):
        if self.command == "GET" and self.path == "/health":
            return  # the healthcheck runs every few seconds
        text = TOKEN_IN_PATH_RE.sub(r"\1<hidden>", fmt % args)
        print(f"{self.address_string()} {text}", flush=True)


def stop(*_):
    """SIGTERM: before the database is set up, exit at once; after, shut down gracefully."""
    if not READY.is_set():
        sys.exit(0)
    STOP.set()


def main() -> None:
    # As PID 1 in its container, Python ignores SIGTERM unless it handles it, and docker
    # stop or a rollout would wait for its timeout and then kill it.
    signal.signal(signal.SIGTERM, stop)
    warning = secret_warning(SECRET)
    if warning:
        log(warning)
    log(api.status_line())
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"receiver listening on :{PORT} (signature check: {'on' if SECRET else 'OFF'}, TZ {TZ})",
          flush=True)
    try:
        wait_for_db(DB_DSN)
        problems = new_install_problems(os.environ, ALLOW_UNSIGNED)
        if problems and is_new_database(DB_DSN):
            raise SetupError("a new install needs these settings first (in .env, then "
                             "docker compose up -d):\n- " + "\n- ".join(problems))
        setup_database(DB_DSN, TZ, GRAFANA_DB_PASSWORD)
    except SetupError as exc:
        log(f"receiver cannot start: {exc}")
        sys.exit(2)
    READY.set()
    print("database ready: migrations applied, dash views rebuilt", flush=True)
    if PAIRING_TOKEN and len(PAIRING_TOKEN) < pairing.MIN_TOKEN:
        log(f"PAIRING_TOKEN is ignored: it needs at least {pairing.MIN_TOKEN} characters")
    if PAIRING_LOG:
        print(pairing.log_block(PUBLIC_URL, SECRET, page=PAIRING_PAGE,
                                token=len(PAIRING_TOKEN) >= pairing.MIN_TOKEN), flush=True)
    STOP.wait()
    # Stop taking new connections, then give the requests in flight a moment to finish, so
    # a rollout doesn't cut off a payload halfway.
    server.shutdown()
    if not IN_FLIGHT.wait_idle(SHUTDOWN_GRACE):
        log(f"stopping with {IN_FLIGHT.count} request(s) still running after {SHUTDOWN_GRACE} s")
    server.server_close()
    print("receiver stopped", flush=True)


if __name__ == "__main__":
    main()
