-- A per-day rollup for the data and sync views, and the ledger's device column.
--
-- dash.data_sources and dash.data_types aggregated the whole records table on every call
-- (count(*), min(ts), max(ts), max(received_at) GROUP BY install, payload_source, type,
-- source_app), and data_types then ran up to 28 EXISTS probes per type. With a few million
-- records that takes tens of seconds, so /api/catalog and /api/sync timed out.
--
-- record_rollup_days holds the same aggregates per local day. The receiver refreshes the
-- days a payload touches (receiver.refresh_rollup) and rebuilds the table from records in
-- the same transaction that rebuilds the dash views (receiver.rebuild_views), so a fresh
-- database and a history import both stay exact. Day records keep their own date; every
-- other record is on the local day of its ts, the same rule the metric views use.
--
-- The ledger selected the device out of every payload body on each call too; the device
-- column keeps that read out of the JSON bodies.

ALTER TABLE payloads ADD COLUMN IF NOT EXISTS device text;
UPDATE payloads SET device = body ->> 'device' WHERE device IS NULL AND body ? 'device';

CREATE TABLE IF NOT EXISTS record_rollup_days (
    install text NOT NULL,
    payload_source text NOT NULL,
    type text NOT NULL,
    source_app text,
    day date NOT NULL,
    records bigint NOT NULL,
    first_time timestamptz NOT NULL,
    last_time timestamptz NOT NULL,
    last_received timestamptz
);
-- source_app is NULL for records that name no writing app, so distinct NULLs would repeat.
CREATE UNIQUE INDEX IF NOT EXISTS record_rollup_days_key
    ON record_rollup_days (install, payload_source, type, source_app, day) NULLS NOT DISTINCT;

-- The time zone the day keys were built in; a stack that changes TZ rebuilds the table.
CREATE TABLE IF NOT EXISTS rollup_state (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    tz text NOT NULL
);

-- The bucket side stays a live aggregate: a bucket is already one row per window, so it is
-- small. This index groups it without a sort and gives the per-install filters a lead.
CREATE INDEX IF NOT EXISTS buckets_install_source_type_start
    ON buckets (install, payload_source, type, bucket_start);

-- The workouts view looks for an overlapping copy from another app for every workout in the
-- range. This index answers that probe for one workout, and carries the two columns the
-- test reads, so the join never walks the whole table.
CREATE INDEX IF NOT EXISTS records_exercise_start
    ON records (install, start_ts, ts) INCLUDE (id, source_app) WHERE type = 'exercise';
