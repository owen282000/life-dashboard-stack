"""Read-only queries on the dash views, shared by the HTTP API (api.py) and the MCP server.

Every query reads the dash views and nothing else, through a connection as dash_ro: a
database user that can only SELECT from the dash schema. The connection is read-only on
three levels: the role's grants, the role's default_transaction_read_only, and the same
setting again in the connection options. Days are local days in the stack's TZ, and
timestamps come back in that zone.

The functions take plain values (dates, a phone label, a metric name), check them, and
return JSON-ready dicts: dates as YYYY-MM-DD, timestamps as ISO 8601 with their offset,
numbers rounded. A bad value raises BadRequest, an unknown phone NotFound.
"""

import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta

import psycopg
from psycopg.rows import dict_row

PHONE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STATEMENT_TIMEOUT = "15s"


class BadRequest(ValueError):
    """A parameter is missing, malformed or out of range."""


class NotFound(LookupError):
    """The phone has never sent data."""


# ------------------------------------------------------------------ metrics

# A metric is one value per phone and local day. sql selects install, day and value from
# one view, with {where} for the day range and the phone. sum_metric: a day without a row
# counts as zero in a period's mean (no workout that day means 0 minutes of exercise).
_WHERE = "day BETWEEN %(start)s AND %(end)s AND (%(phone)s::text IS NULL OR install = %(phone)s)"


def _totals(column: str) -> str:
    return f"SELECT install, day, {column} AS value FROM dash.activity_days WHERE {{where}}"


def _ring(column: str) -> str:
    return f"SELECT install, day, {column} AS value FROM dash.ring_days WHERE {{where}}"


def _measure(measure: str) -> str:
    return ("SELECT install, day, avg(avg) AS value FROM dash.measurement_days"
            f" WHERE measure = '{measure}' AND {{where}} GROUP BY install, day")


METRICS: dict[str, dict] = {
    "steps": {"unit": "steps", "about": "Steps per day, counted once across phone and watch",
              "sql": "SELECT install, day, steps::float8 AS value FROM dash.activity_days WHERE {where}"},
    "distance_km": {"unit": "km", "about": "Distance per day",
                    "sql": "SELECT install, day, distance_m / 1000 AS value FROM dash.activity_days WHERE {where}"},
    "active_kcal": {"unit": "kcal", "about": "Active energy per day",
                    "sql": "SELECT install, day, active_kcal AS value FROM dash.activity_days WHERE {where}"},
    "total_kcal": {"unit": "kcal", "about": "Total energy per day",
                   "sql": "SELECT install, day, total_kcal AS value FROM dash.activity_days WHERE {where}"},
    "floors": {"unit": "floors", "about": "Floors climbed per day", "sql": _totals("floors")},
    "elevation_m": {"unit": "m", "about": "Elevation gained per day (Android)", "sql": _totals("elevation_m")},
    "wheelchair_pushes": {"unit": "pushes", "about": "Wheelchair pushes per day (Android)",
                          "sql": _totals("wheelchair_pushes::float8")},
    "daylight_min": {"unit": "min", "about": "Time in daylight per day (iPhone with an Apple Watch)",
                     "sql": _totals("daylight_min")},
    "move_kcal": {"unit": "kcal", "about": "Move ring: active energy per day (iPhone)", "sql": _ring("move_kcal")},
    "ring_exercise_min": {"unit": "min", "about": "Exercise ring: minutes per day (iPhone)",
                          "sql": _ring("exercise_min")},
    "stand_h": {"unit": "h", "about": "Stand ring: hours with a minute of standing per day (iPhone)",
                "sql": _ring("stand_h")},
    "exercise_min": {"unit": "min", "about": "Workout minutes per day", "sum_metric": True,
                     "sql": "SELECT install, day, sum(minutes) AS value FROM dash.workouts"
                            " WHERE {where} GROUP BY install, day"},
    "sleep_h": {"unit": "h", "about": "Hours asleep per night, on the date you woke up",
                "sql": "SELECT install, day, asleep_h AS value FROM dash.sleep_main WHERE {where}"},
    "in_bed_h": {"unit": "h", "about": "Hours in bed per night",
                 "sql": "SELECT install, day, in_bed_h AS value FROM dash.sleep_main WHERE {where}"},
    "deep_sleep_h": {"unit": "h", "about": "Hours of deep sleep per night (nights with stages)",
                     "sql": "SELECT install, day, deep_h AS value FROM dash.sleep_main WHERE {where}"
                            " AND deep_h IS NOT NULL"},
    "rem_sleep_h": {"unit": "h", "about": "Hours of REM sleep per night (nights with stages)",
                    "sql": "SELECT install, day, rem_h AS value FROM dash.sleep_main WHERE {where}"
                           " AND rem_h IS NOT NULL"},
    "sleep_hr_low": {"unit": "bpm", "about": "Lowest 10-minute average heart rate during the night",
                     "sql": "SELECT install, day, hr_low AS value FROM dash.sleep_nights WHERE {where}"
                            " AND hr_low IS NOT NULL"},
    "heart_rate": {"unit": "bpm", "about": "Mean heart rate per day",
                   "sql": "SELECT install, day, bpm AS value FROM dash.heart_days WHERE {where}"},
    "resting_heart_rate": {"unit": "bpm", "about": "Resting heart rate as the watch reports it",
                           "sql": _measure("resting_heart_rate")},
    "hrv_rmssd": {"unit": "ms", "about": "Heart rate variability, RMSSD (Android)", "sql": _measure("rmssd")},
    "hrv_sdnn": {"unit": "ms", "about": "Heart rate variability, SDNN (iPhone)", "sql": _measure("sdnn")},
    "oxygen_saturation": {"unit": "%", "about": "SpO2", "sql": _measure("oxygen_saturation")},
    "respiratory_rate": {"unit": "/min", "about": "Breathing rate", "sql": _measure("respiratory_rate")},
    "vo2_max": {"unit": "ml/kg/min", "about": "VO2 max", "sql": _measure("vo2_max")},
    "weight": {"unit": "kg", "about": "First weighing of the day",
               "sql": "SELECT install, day, kg AS value FROM dash.weight_days WHERE {where}"},
    "body_fat": {"unit": "%", "about": "Body fat", "sql": _measure("body_fat")},
    "systolic": {"unit": "mmHg", "about": "Blood pressure, systolic", "sql": _measure("systolic")},
    "diastolic": {"unit": "mmHg", "about": "Blood pressure, diastolic", "sql": _measure("diastolic")},
    "blood_glucose": {"unit": "mmol/L", "about": "Blood glucose", "sql": _measure("blood_glucose")},
    "wrist_temperature": {"unit": "°C", "about": "Wrist temperature during sleep, on the date you woke up (iPhone)",
                          "sql": _measure("sleeping_wrist_temperature")},
    "breathing_disturbances": {"unit": "events/h",
                               "about": "Breathing disturbances per hour of sleep, on the date you woke up "
                                        "(iPhone with an Apple Watch)",
                               "sql": _measure("breathing_disturbances")},
    "walking_speed": {"unit": "m/s", "about": "Walking speed (iPhone)", "sql": _measure("walking_speed")},
    "walking_step_length": {"unit": "m", "about": "Walking step length (iPhone)",
                            "sql": _measure("walking_step_length")},
    "walking_asymmetry": {"unit": "%", "about": "Share of a walk with uneven steps (iPhone)",
                          "sql": _measure("walking_asymmetry")},
    "walking_double_support": {"unit": "%", "about": "Share of a walk with both feet on the ground (iPhone)",
                               "sql": _measure("walking_double_support")},
    "walking_steadiness": {"unit": "%", "about": "Walking steadiness score, 0 to 100 (iPhone)",
                           "sql": _measure("walking_steadiness")},
    "screen_min": {"unit": "min", "about": "Screen time per day, all apps (Android only)",
                   "sql": "SELECT install, day, sum(total_min)::float8 AS value FROM dash.screen_days"
                          " WHERE {where} GROUP BY install, day"},
}


# ------------------------------------------------------------------ what reads what

# The payload keys each answer reads, for the catalog. A metric has data on a phone when
# every key it names is stored there; HRV also needs the payload source that measures it
# that way. The views read windows (buckets) of heart rate only, so for any other key
# only records count.
METRIC_TYPES: dict[str, tuple[tuple[str, ...], str | None]] = {
    "steps": (("daily_totals",), None), "distance_km": (("daily_totals",), None),
    "active_kcal": (("daily_totals",), None), "total_kcal": (("daily_totals",), None),
    "floors": (("daily_totals",), None), "elevation_m": (("daily_totals",), None),
    "wheelchair_pushes": (("daily_totals",), None), "daylight_min": (("daily_totals",), None),
    "move_kcal": (("activity_rings",), None), "ring_exercise_min": (("activity_rings",), None),
    "stand_h": (("activity_rings",), None),
    "exercise_min": (("exercise",), None),
    "sleep_h": (("sleep",), None), "in_bed_h": (("sleep",), None),
    "deep_sleep_h": (("sleep",), None), "rem_sleep_h": (("sleep",), None),
    "sleep_hr_low": (("sleep", "heart_rate"), None),
    "heart_rate": (("heart_rate",), None),
    "resting_heart_rate": (("resting_heart_rate",), None),
    "hrv_rmssd": (("heart_rate_variability",), "health_connect"),
    "hrv_sdnn": (("heart_rate_variability",), "healthkit_ios"),
    "oxygen_saturation": (("oxygen_saturation",), None),
    "respiratory_rate": (("respiratory_rate",), None),
    "vo2_max": (("vo2_max",), None),
    "weight": (("weight",), None), "body_fat": (("body_fat",), None),
    "systolic": (("blood_pressure",), None), "diastolic": (("blood_pressure",), None),
    "blood_glucose": (("blood_glucose",), None),
    "wrist_temperature": (("sleeping_wrist_temperature",), None),
    "breathing_disturbances": (("breathing_disturbances",), None),
    "walking_speed": (("walking_speed",), None), "walking_step_length": (("walking_step_length",), None),
    "walking_asymmetry": (("walking_asymmetry",), None),
    "walking_double_support": (("walking_double_support",), None),
    "walking_steadiness": (("walking_steadiness",), None),
    "screen_min": (("screen_time",), None),
}

# The fields of /api/days (and daily_summary) and the key each one comes from.
DAY_FIELDS: dict[str, str] = {
    "steps": "daily_totals", "distance_km": "daily_totals", "active_kcal": "daily_totals",
    "total_kcal": "daily_totals", "sleep_h": "sleep", "in_bed_h": "sleep",
    "exercise_min": "exercise", "workouts": "exercise", "screen_min": "screen_time",
    "resting_hr": "resting_heart_rate", "weight_kg": "weight",
    "floors": "daily_totals", "elevation_m": "daily_totals", "wheelchair_pushes": "daily_totals",
    "daylight_min": "daily_totals",
}

# Daily totals carry these only while their type is switched on in the app, so the day
# field and the metric of that name have data when the type's own key is stored as well.
# That key is not read itself: its records stay read=false, like raw steps.
TOTALS_NEED: dict[str, str] = {
    "floors": "floors_climbed", "elevation_m": "elevation_gained",
    "wheelchair_pushes": "wheelchair_pushes", "daylight_min": "time_in_daylight",
}

# The lists of nights, workouts, screen time and rings, and the key each one reads.
LISTS: dict[str, str] = {"sleep": "sleep", "workouts": "exercise", "screen_time": "screen_time",
                         "rings": "activity_rings"}

WINDOWS_READ = {"heart_rate"}  # keys whose windows the views read
CADENCE_DAYS = 28               # the window of dash.data_types' cadence


# ------------------------------------------------------------------ input checks

def parse_day(value, name: str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise BadRequest(f"{name} must be a date as YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise BadRequest(f"{name} is not a valid date: {value}") from None


def check_phone(phone) -> str | None:
    if phone is None or phone == "":
        return None
    if not isinstance(phone, str) or not PHONE_RE.match(phone):
        raise BadRequest("phone must be a label: lowercase letters, digits, - and _, at most 32 characters")
    return phone


def check_range(start: date, end: date, max_days: int) -> None:
    if end < start:
        raise BadRequest("from must be on or before to")
    if (end - start).days + 1 > max_days:
        raise BadRequest(f"the range is at most {max_days} days")


def check_metric(metric) -> str:
    if metric not in METRICS:
        raise BadRequest("metric must be one of: " + ", ".join(METRICS))
    return metric


# ------------------------------------------------------------------ values

def _value(v):
    if isinstance(v, float):
        return round(v, 2)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return v


def _clean(row: dict) -> dict:
    return {k: _value(v) for k, v in row.items()}


def _capped(rows: list[dict], limit: int) -> tuple[list[dict], bool]:
    return [_clean(r) for r in rows[:limit]], len(rows) > limit


# ------------------------------------------------------------------ reader

class Reader:
    """Queries over one read-only connection."""

    def __init__(self, conn: psycopg.Connection):
        self.conn = conn
        self.tz = conn.execute("SELECT dash.tz() AS tz").fetchone()["tz"]
        # Timestamps come back in the stack's zone, like the days they belong to.
        conn.execute("SELECT set_config('TimeZone', %s, false)", (self.tz,))

    def _all(self, text: str, params=None) -> list[dict]:
        return self.conn.execute(text, params).fetchall()

    def today(self) -> date:
        return self.conn.execute("SELECT dash.today() AS d").fetchone()["d"]

    def default_range(self, start, end, span: int) -> tuple[date, date]:
        """from and to as dates; to defaults to today, from to span days up to to."""
        end = parse_day(end, "to") if end not in (None, "") else self.today()
        start = parse_day(start, "from") if start not in (None, "") else end - timedelta(days=span - 1)
        return start, end

    def require_phone(self, phone) -> str | None:
        phone = check_phone(phone)
        if phone is not None:
            found = self.conn.execute("SELECT 1 FROM dash.installs WHERE install = %s LIMIT 1", (phone,))
            if found.fetchone() is None:
                raise NotFound(f"no phone with the label {phone}")
        return phone

    # -------------------------------------------------------------- phones

    def phones(self) -> list[dict]:
        rows = self._all(
            """
            WITH i AS (
                SELECT install,
                       array_agg(DISTINCT platform ORDER BY platform) AS platforms,
                       max(device) AS device,
                       max(last_received) AS last_received,
                       (array_agg(app_version ORDER BY last_received DESC NULLS LAST)
                            FILTER (WHERE app_version IS NOT NULL))[1] AS app_version
                FROM dash.installs GROUP BY install
            ),
            d AS (
                SELECT install, min(day) AS first_day, max(day) AS last_day FROM (
                    SELECT install, day FROM dash.activity_days
                    UNION ALL SELECT install, day FROM dash.sleep_main
                    UNION ALL SELECT install, day FROM dash.screen_days
                ) x GROUP BY install
            )
            SELECT i.install AS phone, i.platforms, i.device, i.app_version, i.last_received,
                   extract(epoch FROM now() - i.last_received)::float8 / 3600 AS hours_since,
                   d.first_day, d.last_day
            FROM i LEFT JOIN d USING (install)
            ORDER BY i.install
            """
        )
        return [_clean(r) for r in rows]

    # -------------------------------------------------------------- days

    def days(self, start: date, end: date, phone: str | None, limit: int) -> tuple[list[dict], bool]:
        rows = self._all(
            f"""
            WITH a AS (SELECT install, day, steps, distance_m, active_kcal, total_kcal,
                              floors, elevation_m, wheelchair_pushes, daylight_min
                       FROM dash.activity_days WHERE {_WHERE}),
                 s AS (SELECT install, day, asleep_h, in_bed_h FROM dash.sleep_main WHERE {_WHERE}),
                 w AS (SELECT install, day, sum(minutes) AS exercise_min, count(*)::int AS workouts
                       FROM dash.workouts WHERE {_WHERE} GROUP BY install, day),
                 sc AS (SELECT install, day, sum(total_min)::int AS screen_min
                        FROM dash.screen_days WHERE {_WHERE} GROUP BY install, day),
                 -- The type predicate and the ts range let the join read only this
                 -- measurement through records_type_ts; measurement_days would first
                 -- aggregate every measurement type over the whole table.
                 rh AS (SELECT install, day, avg(avg) AS resting_hr FROM (
                            SELECT install, day, payload_source, type, measure, unit, avg(value) AS avg
                            FROM dash.measurements
                            WHERE type = 'resting_heart_rate'
                              AND "time" >= dash.day_start(%(start)s)
                              AND "time" < dash.day_start(%(end)s::date + 1)
                              AND (%(phone)s::text IS NULL OR install = %(phone)s)
                            GROUP BY install, day, payload_source, type, measure, unit
                        ) x GROUP BY install, day),
                 wt AS (SELECT install, day, kg FROM dash.weight_days WHERE {_WHERE}),
                 k AS (SELECT install, day FROM a UNION SELECT install, day FROM s
                       UNION SELECT install, day FROM w UNION SELECT install, day FROM sc
                       UNION SELECT install, day FROM rh UNION SELECT install, day FROM wt)
            SELECT k.day, k.install AS phone, a.steps, a.distance_m / 1000 AS distance_km,
                   a.active_kcal, a.total_kcal, s.asleep_h AS sleep_h, s.in_bed_h,
                   w.exercise_min, w.workouts, sc.screen_min, rh.resting_hr, wt.kg AS weight_kg,
                   a.floors, a.elevation_m, a.wheelchair_pushes, a.daylight_min,
                   k.day < dash.today() AS complete
            FROM k
            LEFT JOIN a USING (install, day) LEFT JOIN s USING (install, day)
            LEFT JOIN w USING (install, day) LEFT JOIN sc USING (install, day)
            LEFT JOIN rh USING (install, day) LEFT JOIN wt USING (install, day)
            ORDER BY k.install, k.day
            LIMIT %(limit)s
            """,
            {"start": start, "end": end, "phone": phone, "limit": limit + 1},
        )
        return _capped(rows, limit)

    # -------------------------------------------------------------- sleep

    def sleep(self, start: date, end: date, phone: str | None, limit: int) -> tuple[list[dict], bool]:
        rows = self._all(
            f"""
            SELECT day, install AS phone, start_time AS bedtime, end_time AS wake_time,
                   asleep_h, in_bed_h, deep_h, light_h, rem_h, awake_h, has_stages,
                   hr_low, hr_avg, source_app, complete
            FROM dash.sleep_nights WHERE {_WHERE}
            ORDER BY install, day
            LIMIT %(limit)s
            """,
            {"start": start, "end": end, "phone": phone, "limit": limit + 1},
        )
        return _capped(rows, limit)

    # -------------------------------------------------------------- workouts

    def workouts(self, start: date, end: date, phone: str | None, limit: int) -> tuple[list[dict], bool]:
        rows = self._all(
            f"""
            SELECT day, install AS phone, "time" AS start_time, end_time, activity, minutes,
                   active_minutes, active_kcal, distance_m / 1000 AS distance_km, source_app
            FROM dash.workouts WHERE {_WHERE}
            ORDER BY "time", install
            LIMIT %(limit)s
            """,
            {"start": start, "end": end, "phone": phone, "limit": limit + 1},
        )
        return _capped(rows, limit)

    # -------------------------------------------------------------- rings

    def rings(self, start: date, end: date, phone: str | None, limit: int) -> tuple[list[dict], bool]:
        rows = self._all(
            f"""
            SELECT day, install AS phone, move_kcal, move_goal_kcal, move_min, move_goal_min,
                   exercise_min, exercise_goal_min, stand_h, stand_goal_h, paused, complete
            FROM dash.ring_days WHERE {_WHERE}
            ORDER BY install, day
            LIMIT %(limit)s
            """,
            {"start": start, "end": end, "phone": phone, "limit": limit + 1},
        )
        return _capped(rows, limit)

    # -------------------------------------------------------------- screen time

    def screen_time(self, day: date, phone: str | None, top: int) -> list[dict]:
        params = {"start": day, "end": day, "phone": phone, "top": top}
        phones = self._all(
            f"""
            SELECT install AS phone, device, total_min, filtered_min, app_filter, apps, last_use, complete
            FROM dash.screen_days WHERE {_WHERE}
            ORDER BY install, device
            """,
            params,
        )
        apps = self._all(
            f"""
            SELECT install, device, app, package, minutes, last_used FROM (
                SELECT install, device, app, package, minutes, last_used,
                       row_number() OVER (PARTITION BY install, device
                                          ORDER BY minutes DESC NULLS LAST, app) AS n
                FROM dash.screen_apps WHERE {_WHERE}
            ) x WHERE n <= %(top)s
            ORDER BY install, device, n
            """,
            params,
        )
        out = []
        for p in phones:
            entry = _clean(p)
            entry["top_apps"] = [
                _clean({k: a[k] for k in ("app", "package", "minutes", "last_used")})
                for a in apps if a["install"] == p["phone"] and a["device"] == p["device"]
            ]
            out.append(entry)
        return out

    # -------------------------------------------------------------- series and trend

    def series(self, metric: str, start: date, end: date, phone: str | None, limit: int) -> tuple[list[dict], bool]:
        spec = METRICS[check_metric(metric)]
        rows = self._all(
            f"SELECT day, install AS phone, value FROM ({spec['sql'].format(where=_WHERE)}) m"
            " WHERE value IS NOT NULL ORDER BY install, day LIMIT %(limit)s",
            {"start": start, "end": end, "phone": phone, "limit": limit + 1},
        )
        return _capped(rows, limit)

    def trend(self, metric: str, days: int, phone: str | None) -> list[dict]:
        """The last `days` complete days (up to yesterday) against the `days` before them."""
        spec = METRICS[check_metric(metric)]
        end = self.today() - timedelta(days=1)
        start = end - timedelta(days=days - 1)
        prev_end = start - timedelta(days=1)
        prev_start = prev_end - timedelta(days=days - 1)
        rows = self._all(
            f"SELECT day, install, value FROM ({spec['sql'].format(where=_WHERE)}) m"
            " WHERE value IS NOT NULL ORDER BY install, day",
            {"start": prev_start, "end": end, "phone": phone},
        )
        by_phone: dict[str, list[dict]] = {}
        for r in rows:
            by_phone.setdefault(r["install"], []).append(r)
        if phone is not None:
            by_phone.setdefault(phone, [])
        out = []
        for name, items in sorted(by_phone.items()):
            cur = [r for r in items if r["day"] >= start]
            prev = [r for r in items if r["day"] <= prev_end]
            out.append(_trend_entry(name, metric, spec, cur, prev, (start, end), (prev_start, prev_end), days))
        return out

    # -------------------------------------------------------------- catalog and sync

    def _installs(self, phone: str | None) -> list[dict]:
        return self._all(
            """
            SELECT install, payload_source, platform, device, app_version, last_received, hours_since,
                   payloads_24h, last_sequence
            FROM dash.installs WHERE %(phone)s::text IS NULL OR install = %(phone)s
            ORDER BY install, payload_source
            """,
            {"phone": phone},
        )

    def catalog(self, phone: str | None, limit: int) -> tuple[list[dict], bool]:
        """Per phone: the stored types with their days and writing apps, and what reads them."""
        installs = self._installs(phone)
        rows = self._all(
            """
            SELECT install, type, payload_source, records, windows, sources, first_day, last_day
            FROM dash.data_types WHERE %(phone)s::text IS NULL OR install = %(phone)s
            ORDER BY install, type, payload_source
            LIMIT %(limit)s
            """,
            {"phone": phone, "limit": limit + 1},
        )
        types, truncated = _capped(rows, limit)
        out = []
        for name in dict.fromkeys(i["install"] for i in installs):
            mine = [t for t in types if t["install"] == name]
            reads, used = _reads(mine)
            out.append({
                "phone": name,
                "platforms": sorted({i["platform"] for i in installs if i["install"] == name}),
                "types": [{**{k: v for k, v in t.items() if k != "install"}, "read": id(t) in used}
                          for t in mine],
                "reads": reads,
            })
        return out, truncated

    def sync(self, phone: str | None, limit: int) -> tuple[list[dict], bool]:
        """Per phone: the last payload per source, and when each type and app last arrived."""
        installs = self._installs(phone)
        params = {"phone": phone, "limit": limit + 1}
        types = self._all(
            """
            SELECT install, type, payload_source, last_day, last_time, last_received, days_since,
                   active_days, usual_gap_days, quiet
            FROM dash.data_types WHERE %(phone)s::text IS NULL OR install = %(phone)s
            ORDER BY install, type, payload_source
            LIMIT %(limit)s
            """,
            params,
        )
        sources = self._all(
            """
            SELECT install, type, payload_source, source_app, records, windows, last_time, last_received,
                   extract(epoch FROM now() - last_time)::float8 / 86400 AS days_since
            FROM dash.data_sources WHERE %(phone)s::text IS NULL OR install = %(phone)s
            ORDER BY install, type, payload_source, last_time DESC, source_app
            LIMIT %(limit)s
            """,
            params,
        )
        by_type = {(t["install"], t["type"], t["payload_source"]): t for t in types}
        for s in sources:
            s["quiet"] = _source_quiet(s, by_type.get((s["install"], s["type"], s["payload_source"])))
        types, cut_types = _capped(types, limit)
        sources, cut_sources = _capped(sources, limit)
        out = []
        for name in dict.fromkeys(i["install"] for i in installs):
            mine = [i for i in installs if i["install"] == name]
            seen = [i["last_received"] for i in mine if i["last_received"] is not None]
            hours = [i["hours_since"] for i in mine if i["hours_since"] is not None]
            out.append({
                "phone": name,
                "last_received": _value(max(seen)) if seen else None,
                "hours_since": _value(min(hours)) if hours else None,
                "payload_sources": [_clean({k: v for k, v in i.items() if k not in ("install", "device")})
                                    for i in mine],
                "quiet": [t["type"] for t in types if t["install"] == name and t["quiet"]],
                "types": [{k: v for k, v in t.items() if k != "install"} for t in types if t["install"] == name],
                "sources": [{k: v for k, v in s.items() if k not in ("install", "payload_source")}
                            for s in sources if s["install"] == name],
            })
        return out, cut_types or cut_sources


def _readable(types: list[dict], key: str, source: str | None = None) -> list[dict]:
    """The rows of one key that the views read: its records, or for heart rate its windows too."""
    return [t for t in types if t["type"] == key and (source is None or t["payload_source"] == source)
            and (t["records"] > 0 or (key in WINDOWS_READ and t["windows"] > 0))]


def _span(rows: list[dict]) -> list[str] | None:
    """[first day, last day] over the rows, or None without rows."""
    if not rows:
        return None
    return [min(r["first_day"] for r in rows), max(r["last_day"] for r in rows)]


def _reads(types: list[dict]) -> tuple[dict, set[int]]:
    """What one phone's stored types answer, and which of its rows something reads."""
    used: set[int] = set()

    def take(key, source=None):
        rows = _readable(types, key, source)
        used.update(id(r) for r in rows)
        return rows

    def stored(name):
        need = TOTALS_NEED.get(name)
        return _span([t for t in types if t["type"] == need and (t["records"] > 0 or t["windows"] > 0)]
                     ) if need else True

    reads: dict = {"days": [field for field, key in DAY_FIELDS.items() if stored(field) and take(key)]}
    for name, key in LISTS.items():
        reads[name] = _span(take(key))
    metrics = {}
    for metric, (keys, source) in METRIC_TYPES.items():
        spans = [_span(take(key, source)) for key in keys]
        if metric in TOTALS_NEED:
            spans.append(stored(metric))
        if all(spans):
            first, last = max(s[0] for s in spans), min(s[1] for s in spans)
            if first <= last:
                metrics[metric] = [first, last]
    reads["metrics"] = metrics
    return reads, used


def _source_quiet(source: dict, kind: dict | None) -> bool | None:
    """The type's rule for one writing app: quiet when it wrote the type in the 28 days up to
    the type's newest record and its own newest record is older than twice the type's usual
    gap. An app that stopped before those 28 days is history, not quiet. None when the type
    has no cadence."""
    if kind is None or kind["quiet"] is None or source["days_since"] is None:
        return None
    recent = source["last_time"].date() > kind["last_day"] - timedelta(days=CADENCE_DAYS)
    return recent and source["days_since"] > 2 * kind["usual_gap_days"]


def _stats(items: list[dict], days: int, sum_metric: bool) -> dict:
    values = [r["value"] for r in items]
    if sum_metric:
        mean = sum(values) / days if days else None
    else:
        mean = sum(values) / len(values) if values else None
    stats = {"days_with_data": len(values), "mean": mean}
    if values:
        lo = min(items, key=lambda r: r["value"])
        hi = max(items, key=lambda r: r["value"])
        stats.update(min=lo["value"], min_day=lo["day"], max=hi["value"], max_day=hi["day"])
        if sum_metric:
            stats["total"] = sum(values)
    return _clean(stats)


def _trend_entry(phone, metric, spec, cur, prev, period, prev_period, days) -> dict:
    sum_metric = spec.get("sum_metric", False)
    now = _stats(cur, days, sum_metric)
    before = _stats(prev, days, sum_metric)
    change = change_pct = None
    if cur and prev and now["mean"] is not None and before["mean"] is not None:
        change = now["mean"] - before["mean"]
        if before["mean"]:
            change_pct = change / before["mean"] * 100
    return {
        "phone": phone, "metric": metric, "unit": spec["unit"],
        "period": {"from": period[0].isoformat(), "to": period[1].isoformat(), **now},
        "previous": {"from": prev_period[0].isoformat(), "to": prev_period[1].isoformat(),
                     "days_with_data": before["days_with_data"], "mean": before["mean"]},
        "change": _value(change), "change_pct": _value(change_pct),
    }


@contextmanager
def open_reader(conninfo: str = ""):
    """A Reader on a new read-only connection. An empty conninfo uses the PG* variables.

    JIT is off: these queries take tens of milliseconds, and compiling one costs more than
    that (0.3 s for the catalog over a year of four phones).
    """
    conn = psycopg.connect(
        conninfo, autocommit=True, row_factory=dict_row, connect_timeout=5,
        options=f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_TIMEOUT} -c jit=off",
    )
    try:
        yield Reader(conn)
    finally:
        conn.close()
