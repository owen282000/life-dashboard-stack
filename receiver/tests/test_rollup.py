"""The per-day rollup behind dash.data_sources and dash.data_types.

Ingest refreshes the days a payload touched; the receiver rebuilds the whole table with the
dash views at every start. These tests cover every path that changes a rollup row: an insert,
an upsert that moves a record to another day and writing app, a deletion, a rebuild, a raw
write that only the rebuild picks up, payloads of one install that arrive at once, and a
start after records changed behind the receiver's back.
"""

import json
import threading

import psycopg

import receiver
from conftest import RO_PASSWORD, envelope, post, query

DAY_SQL = """
SELECT coalesce(day::text, ''), records, first_time::text, last_time::text
FROM record_rollup_days
WHERE type = %s AND source_app IS NOT DISTINCT FROM %s
ORDER BY day
"""

DATA_SOURCES_SQL = """
SELECT install, payload_source, type, source_app, records, windows,
       first_time::text, last_time::text, last_received::text
FROM dash.data_sources
ORDER BY install, payload_source, type, source_app
"""


def test_rollup_follows_insert_update_and_delete(db):
    post(
        db,
        envelope(
            1,
            heart_rate=[
                {
                    "bpm": 60,
                    "time": "2026-10-01T08:00:00Z",
                    "uuid": "a",
                    "source": "watch",
                },
                {
                    "bpm": 61,
                    "time": "2026-10-02T08:00:00Z",
                    "uuid": "b",
                    "source": "watch",
                },
            ],
        ),
        install="phone",
    )
    assert query(db, DAY_SQL, ("heart_rate", "watch")) == [
        ("2026-10-01", 1, "2026-10-01 08:00:00+00", "2026-10-01 08:00:00+00"),
        ("2026-10-02", 1, "2026-10-02 08:00:00+00", "2026-10-02 08:00:00+00"),
    ]

    # A newer payload revises "b" onto another day: the old day must lose its row.
    post(
        db,
        envelope(
            2,
            heart_rate=[
                {
                    "bpm": 62,
                    "time": "2026-10-03T08:00:00Z",
                    "uuid": "b",
                    "source": "watch",
                },
            ],
        ),
        install="phone",
    )
    assert query(db, DAY_SQL, ("heart_rate", "watch")) == [
        ("2026-10-01", 1, "2026-10-01 08:00:00+00", "2026-10-01 08:00:00+00"),
        ("2026-10-03", 1, "2026-10-03 08:00:00+00", "2026-10-03 08:00:00+00"),
    ]

    # Deleting the last record of a day removes the row, not just its count.
    post(
        db,
        envelope(3, deleted_records=[{"type": "heart_rate", "uuid": "a"}]),
        install="phone",
    )
    assert query(db, DAY_SQL, ("heart_rate", "watch")) == [
        ("2026-10-03", 1, "2026-10-03 08:00:00+00", "2026-10-03 08:00:00+00"),
    ]
    assert query(
        db, "SELECT records FROM dash.data_sources WHERE type = 'heart_rate'"
    ) == [(1,)]


def test_rollup_follows_an_upsert_that_changes_the_writing_app(db):
    post(
        db,
        envelope(
            1,
            weight=[
                {
                    "kilograms": 80.0,
                    "time": "2026-10-04T07:00:00Z",
                    "uuid": "w",
                    "source": "scale",
                }
            ],
        ),
        install="phone",
    )
    post(
        db,
        envelope(
            2,
            weight=[
                {
                    "kilograms": 80.2,
                    "time": "2026-10-04T07:00:00Z",
                    "uuid": "w",
                    "source": "fit",
                }
            ],
        ),
        install="phone",
    )
    assert query(db, DAY_SQL, ("weight", "scale")) == []
    assert query(db, DAY_SQL, ("weight", "fit")) == [
        ("2026-10-04", 1, "2026-10-04 07:00:00+00", "2026-10-04 07:00:00+00"),
    ]


def test_rebuild_matches_the_rollup_ingest_kept(db):
    post(
        db,
        envelope(
            1,
            heart_rate=[
                {
                    "bpm": 60,
                    "time": "2026-10-01T08:00:00Z",
                    "uuid": "a",
                    "source": "watch",
                },
                {
                    "bucket_start": "2026-10-03T08:00:00Z",
                    "bucket_end": "2026-10-03T08:01:00Z",
                    "sample_count": 5,
                    "avg": 70.0,
                    "sources": ["strap", "watch"],
                },
            ],
            daily_totals=[{"date": "2026-10-02", "steps": 10}],
        ),
    )
    before = query(db, DATA_SOURCES_SQL)
    with psycopg.connect(db) as conn:
        receiver.rebuild_rollups(conn, "UTC")
    assert query(db, DATA_SOURCES_SQL) == before

    # Records and windows stay on their own writing app, and every install keeps its rows.
    assert {(r[0], r[3], r[4], r[5]) for r in before if r[2] == "heart_rate"} == {
        ("phone", "strap", 0, 1),
        ("phone", "watch", 1, 1),
    }
    assert {(r[0], r[4]) for r in before if r[2] == "daily_totals"} == {("phone", 1)}


def test_data_sources_reads_the_rollup_not_the_records_table(db):
    post(db, envelope(1, daily_totals=[{"date": "2026-10-02", "steps": 10}]))
    assert query(
        db, "SELECT records FROM dash.data_sources WHERE type = 'daily_totals'"
    ) == [(1,)]
    # A write that bypasses ingest is not in the rollup until the same code path that
    # rebuilds the dash views rebuilds it.
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO records (type, ts, uuid, payload_source, data, install)"
            " VALUES ('weight', now(), 'raw', 'health_connect', '{}', 'phone')"
        )
    assert (
        query(db, "SELECT records FROM dash.data_sources WHERE type = 'weight'") == []
    )
    with psycopg.connect(db) as conn:
        receiver.rebuild_rollups(conn, "UTC")
    assert query(db, "SELECT records FROM dash.data_sources WHERE type = 'weight'") == [
        (1,)
    ]


def test_a_time_zone_change_rebuilds_the_day_keys(make_db):
    db = make_db("UTC")
    post(db, envelope(1, heart_rate=[
        {"bpm": 60, "time": "2026-10-05T02:30:00Z", "uuid": "a"}]), install="phone")
    assert query(db, "SELECT day::text FROM record_rollup_days") == [("2026-10-05",)]
    # 02:30 UTC is still 4 October in Los Angeles. The same start that rebuilds the views
    # rebuilds the day keys, so first_day and last_day keep following TZ.
    receiver.setup_database(db, "America/Los_Angeles", "test-ro-password")
    assert query(db, "SELECT day::text FROM record_rollup_days") == [("2026-10-04",)]


DIRECT_SQL = """
    SELECT install, payload_source, type, source_app,
           coalesce(day, dash.local_day(ts)) AS day,
           count(*), min(ts), max(ts), max(received_at)
    FROM records GROUP BY 1, 2, 3, 4, 5
"""

ROLLUP_SQL = """
    SELECT install, payload_source, type, source_app,
           day, records, first_time, last_time, last_received
    FROM record_rollup_days
"""


def assert_rollup_is_exact(db):
    """The rollup has every row a direct aggregate of records has, and nothing else."""
    assert query(db, f"SELECT count(*) FROM (({DIRECT_SQL}) EXCEPT ({ROLLUP_SQL})) x") == [(0,)]
    assert query(db, f"SELECT count(*) FROM (({ROLLUP_SQL}) EXCEPT ({DIRECT_SQL})) x") == [(0,)]


def test_rollup_equals_a_direct_aggregate_of_records(make_db):
    db = make_db("Europe/Amsterdam")
    post(db, envelope(1, heart_rate=[
        {"bpm": 60, "time": "2026-10-04T21:30:00Z", "uuid": "a", "source": "watch"},
        {"bpm": 61, "time": "2026-10-05T06:30:00Z", "uuid": "b"},
    ], daily_totals=[{"date": "2026-10-04", "steps": 5000}]))
    assert_rollup_is_exact(db)


def test_parallel_payloads_of_one_install_on_the_same_days(db):
    # Payloads of one phone that arrive at once and touch the same days, each in its own
    # order of days, with and without a writing app, and with a deletion of a record an
    # earlier round stored. Every one is stored and the rollup counts each record once.
    width, rounds = 16, 3
    results, errors = [], []
    barrier = threading.Barrier(width)

    def send(i):
        try:
            for r in range(rounds):
                records = []
                for d in range(3):
                    day = 10 + (i + d) % 3
                    record = {"bpm": 60 + d, "time": f"2026-11-{day:02d}T12:{i:02d}:{r:02d}Z",
                              "uuid": f"p-{i}-{r}-{d}"}
                    if d:
                        record["source"] = "watch"
                    records.append(record)
                payload = envelope(1000 * r + i, heart_rate=records,
                                   daily_totals=[{"date": f"2026-11-{10 + (i + r) % 3:02d}",
                                                  "steps": 100 * i + r}])
                if r:
                    payload["deleted_records"] = [{"type": "heart_rate", "uuid": f"p-{i}-{r - 1}-0"}]
                barrier.wait(timeout=30)
                results.append(receiver.ingest(db, "phone", json.dumps(payload).encode()))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
            barrier.abort()

    threads = [threading.Thread(target=send, args=(i,)) for i in range(width)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert [status for status, _ in results] == [200] * (width * rounds)
    stored = width * rounds * 3 - width * (rounds - 1)
    assert query(db, "SELECT count(*) FROM records WHERE type = 'heart_rate'") == [(stored,)]
    assert_rollup_is_exact(db)


def test_every_start_counts_the_rollup_again(make_db):
    db = make_db("Europe/Amsterdam")
    post(db, envelope(1, heart_rate=[
        {"bpm": 60, "time": "2026-10-04T08:00:00Z", "uuid": "a", "source": "watch"},
        {"bpm": 61, "time": "2026-10-05T08:00:00Z", "uuid": "b", "source": "watch"},
    ]), install="demo-android")
    post(db, envelope(1, weight=[
        {"kilograms": 80.0, "time": "2026-10-04T07:00:00Z", "uuid": "w", "source": "scale"},
    ]), install="phone")
    assert_rollup_is_exact(db)

    # Behind the receiver's back: the sample phone removed by hand, as docs/install.md
    # describes, and a record written by an older receiver that kept no rollup, as after
    # a rollback. The rollup is not empty and TZ is the same, and the start still counts
    # it again.
    with psycopg.connect(db) as conn:
        conn.execute("DELETE FROM records WHERE install LIKE 'demo-%'")
        conn.execute(
            "INSERT INTO records (type, ts, uuid, source_app, payload_source, data, install)"
            " VALUES ('weight', '2026-10-06T07:00:00Z', 'old', 'scale', 'health_connect', '{}', 'phone')"
        )
    assert query(db, "SELECT count(*) FROM record_rollup_days WHERE install = 'demo-android'") == [(2,)]

    receiver.setup_database(db, "Europe/Amsterdam", RO_PASSWORD)
    assert query(db, "SELECT count(*) FROM record_rollup_days WHERE install = 'demo-android'") == [(0,)]
    assert query(db, "SELECT records FROM dash.data_sources WHERE type = 'weight'") == [(2,)]
    assert_rollup_is_exact(db)
