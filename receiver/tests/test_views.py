"""The dash views: sleep rules, day placement in two time zones, measurements, workouts,
and the catalog of what is stored."""

from datetime import datetime, timedelta, timezone

import pytest

from conftest import envelope, post, query

ZONES = ["Europe/Amsterdam", "America/Los_Angeles"]


def stage(name, start, end, secs, source=None, uuid=None):
    s = {"stage": name, "start_time": start, "end_time": end, "duration_seconds": secs}
    if source:
        s["source"] = source
    if uuid:
        s["uuid"] = uuid
    return s


# ------------------------------------------------------------------ sleep

def ios_night():
    """An iPhone night as the sample generator builds it: Watch stages plus an iPhone in_bed."""
    stages = [
        stage("in_bed", "2026-10-03T21:00:00Z", "2026-10-04T05:30:00Z", 30600, "iPhone", "A"),
        stage("light", "2026-10-03T21:10:00Z", "2026-10-03T23:10:00Z", 7200, "Apple Watch", "B"),
        stage("deep", "2026-10-03T23:10:00Z", "2026-10-04T01:10:00Z", 7200, "Apple Watch", "C"),
        stage("awake", "2026-10-04T01:10:00Z", "2026-10-04T01:40:00Z", 1800, "Apple Watch", "D"),
        stage("rem", "2026-10-04T01:40:00Z", "2026-10-04T03:10:00Z", 5400, "Apple Watch", "E"),
        stage("sleeping", "2026-10-04T03:10:00Z", "2026-10-04T05:10:00Z", 7200, "Apple Watch", "F"),
        # An iPhone-recorded stage inside the night that must not count.
        stage("light", "2026-10-04T05:10:00Z", "2026-10-04T05:20:00Z", 600, "iPhone", "G"),
    ]
    return {"session_end_time": "2026-10-04T05:10:00Z", "duration_seconds": 28800,
            "stages": stages, "uuid": "B", "source": "Apple Watch"}


def test_ios_night_counts_watch_stages_only(db):
    post(db, envelope(None, source="healthkit_ios", sleep=[ios_night()]))
    row = query(db, "SELECT asleep_h, deep_h, light_h, rem_h, awake_h, in_bed_h, has_stages"
                    " FROM dash.sleep_nights")[0]
    assert row == (pytest.approx(7.5), pytest.approx(2.0), pytest.approx(2.0), pytest.approx(1.5),
                   pytest.approx(0.5), pytest.approx(8.0), True)
    stages = query(db, "SELECT stage, minutes FROM dash.sleep_stages ORDER BY time")
    assert [s for s, _ in stages] == ["light", "deep", "awake", "rem", "asleep"]


def test_night_without_stages_uses_duration(db):
    post(db, envelope(1, sleep=[{"session_end_time": "2026-10-04T06:00:00Z", "duration_seconds": 25200,
                                 "stages": [], "uuid": "s", "source": "x"}]))
    assert query(db, "SELECT asleep_h, deep_h, has_stages FROM dash.sleep_nights") == [(7.0, None, False)]


def test_two_sources_on_one_night_give_one_main_session(db):
    post(db, envelope(1, sleep=[
        {"session_end_time": "2026-10-04T06:00:00Z", "duration_seconds": 28800, "uuid": "a", "source": "watch",
         "stages": [stage("light", "2026-10-03T22:00:00Z", "2026-10-04T05:00:00Z", 25200)]},
        {"session_end_time": "2026-10-04T06:05:00Z", "duration_seconds": 24000, "uuid": "b", "source": "phone",
         "stages": []},
    ]))
    rows = query(db, "SELECT source_app, asleep_h FROM dash.sleep_nights")
    assert rows == [("watch", 7.0)]


def tracker_night():
    """An iPhone night from a tracker app that writes one asleep sample over the whole night and
    its stages over the same hours, next to the iPhone's own in bed sample (ha#101)."""
    app = "Sleep Tracker"
    stages = [
        stage("in_bed", "2026-10-03T20:30:00Z", "2026-10-04T05:30:00Z", 32400, "iPhone", "A"),
        stage("sleeping", "2026-10-03T21:00:00Z", "2026-10-04T05:00:00Z", 28800, app, "B"),
        stage("light", "2026-10-03T21:00:00Z", "2026-10-03T23:00:00Z", 7200, app, "C"),
        stage("deep", "2026-10-03T23:00:00Z", "2026-10-04T00:30:00Z", 5400, app, "D"),
        stage("awake", "2026-10-04T00:30:00Z", "2026-10-04T01:00:00Z", 1800, app, "E"),
        stage("rem", "2026-10-04T01:00:00Z", "2026-10-04T02:30:00Z", 5400, app, "F"),
    ]
    return {"session_end_time": "2026-10-04T05:30:00Z", "duration_seconds": 32400,
            "stages": stages, "uuid": "N", "source": app}


def test_overlapping_stages_of_one_source_count_every_moment_once(db):
    post(db, envelope(None, source="healthkit_ios", sleep=[tracker_night()]))
    row = query(db, "SELECT asleep_h, deep_h, light_h, rem_h, awake_h, in_bed_h FROM dash.sleep_nights")[0]
    # 8 hours from 21:00 to 05:00, not 13 hours of records added up. The asleep sample also covers
    # the half hour the stages call awake, and asleep is the more specific of the two.
    assert row == (8.0, 1.5, 2.0, 1.5, 0.0, 9.0)
    stages = query(db, "SELECT stage, start_time::text, end_time::text, minutes FROM dash.sleep_stages ORDER BY time")
    assert stages == [("light", "2026-10-03 21:00:00+00", "2026-10-03 23:00:00+00", 120.0),
                      ("deep", "2026-10-03 23:00:00+00", "2026-10-04 00:30:00+00", 90.0),
                      ("asleep", "2026-10-04 00:30:00+00", "2026-10-04 01:00:00+00", 30.0),
                      ("rem", "2026-10-04 01:00:00+00", "2026-10-04 02:30:00+00", 90.0),
                      ("asleep", "2026-10-04 02:30:00+00", "2026-10-04 05:00:00+00", 150.0)]


def test_time_in_bed_sent_before_the_stages_is_not_a_night_of_its_own(db):
    # The iPhone's in bed sample reaches the app first and goes out as a session of its own. The
    # night with the Watch's stages follows under another uuid, and both stay stored.
    in_bed = stage("in_bed", "2026-10-03T16:30:00Z", "2026-10-04T05:30:00Z", 46800, "iPhone", "A")
    post(db, envelope(None, source="healthkit_ios", sleep=[
        {"session_end_time": "2026-10-04T05:30:00Z", "duration_seconds": 46800, "stages": [in_bed],
         "uuid": "first", "source": "iPhone"}]))
    night = ios_night()
    night["stages"][0] = in_bed
    post(db, envelope(None, source="healthkit_ios", sleep=[night]))
    assert query(db, "SELECT count(*) FROM dash.sleep_sessions") == [(2,)]
    assert query(db, "SELECT source_app, asleep_h, has_stages FROM dash.sleep_nights") == \
        [("Apple Watch", pytest.approx(7.5), True)]


def test_stages_touching_and_overlapping_merge_into_one_timeline(db):
    post(db, envelope(1, sleep=[{
        "session_end_time": "2026-10-04T06:00:00Z", "duration_seconds": 28800, "uuid": "s", "source": "app",
        "stages": [stage("light", "2026-10-03T22:00:00Z", "2026-10-04T00:00:00Z", 7200),
                   stage("light", "2026-10-04T00:00:00Z", "2026-10-04T02:00:00Z", 7200),
                   # Deep wins the hour both claim, awake loses it.
                   stage("deep", "2026-10-04T01:00:00Z", "2026-10-04T03:00:00Z", 7200),
                   stage("awake_in_bed", "2026-10-04T02:30:00Z", "2026-10-04T03:30:00Z", 3600),
                   stage("unknown", "2026-10-04T03:00:00Z", "2026-10-04T06:00:00Z", 10800)]}]))
    assert query(db, "SELECT asleep_h, light_h, deep_h, rem_h, awake_h FROM dash.sleep_nights") == \
        [(5.0, 3.0, 2.0, 0.0, 0.5)]
    assert query(db, "SELECT stage, minutes FROM dash.sleep_stages ORDER BY time") == \
        [("light", 180.0), ("deep", 120.0), ("awake", 30.0)]


def test_session_without_a_source_counts_every_stage_once(db):
    # An older iPhone app named no source on the session, only on its stages.
    night = ios_night()
    del night["source"]
    post(db, envelope(None, source="healthkit_ios", sleep=[night]))
    assert query(db, "SELECT asleep_h, awake_h, has_stages FROM dash.sleep_nights") == \
        [(pytest.approx(7.5 + 1 / 6), pytest.approx(0.5), True)]


def test_versions_of_one_night_from_one_app_keep_the_detailed_one(db):
    # Samsung Health writes a night up to three times from the same start: a part of it, the night
    # with its stages, and a rougher estimate that claims more sleep.
    post(db, envelope(1, sleep=[
        {"session_end_time": "2026-10-04T01:00:00Z", "duration_seconds": 10800, "uuid": "part", "source": "shealth",
         "stages": [stage("light", "2026-10-03T22:00:00Z", "2026-10-04T01:00:00Z", 10800)]},
        {"session_end_time": "2026-10-04T06:00:00Z", "duration_seconds": 28800, "uuid": "night", "source": "shealth",
         "stages": [stage("light", "2026-10-03T22:00:00Z", "2026-10-04T01:00:00Z", 10800),
                    stage("deep", "2026-10-04T01:00:00Z", "2026-10-04T03:00:00Z", 7200),
                    stage("awake", "2026-10-04T03:00:00Z", "2026-10-04T04:00:00Z", 3600),
                    stage("rem", "2026-10-04T04:00:00Z", "2026-10-04T06:00:00Z", 7200)]},
        {"session_end_time": "2026-10-04T06:00:00Z", "duration_seconds": 28800, "uuid": "rough", "source": "shealth",
         "stages": [stage("sleeping", "2026-10-03T22:00:00Z", "2026-10-04T06:00:00Z", 28800)]},
    ]))
    assert query(db, "SELECT asleep_h, deep_h, rem_h FROM dash.sleep_nights") == [(7.0, 2.0, 2.0)]
    assert query(db, "SELECT count(*) FROM dash.sleep_stages") == [(4,)]


def test_nap_with_stages_does_not_replace_a_night_without(db):
    # Two Health Connect apps: a watch that wrote an afternoon nap with stages, and an app that
    # wrote the night as a session without stages. The night is still the longer sleep.
    post(db, envelope(1, sleep=[
        {"session_end_time": "2026-10-04T06:00:00Z", "duration_seconds": 27000, "uuid": "night", "source": "app",
         "stages": []},
        {"session_end_time": "2026-10-04T14:00:00Z", "duration_seconds": 3600, "uuid": "nap", "source": "watch",
         "stages": [stage("light", "2026-10-04T13:00:00Z", "2026-10-04T14:00:00Z", 3600)]},
    ]))
    assert query(db, "SELECT source_app, asleep_h, has_stages FROM dash.sleep_nights") == [("app", 7.5, False)]


def test_hr_low_and_avg_inside_the_main_session(db):
    hr = [{"bpm": 50 if 2 <= h <= 3 else 60, "time": f"2026-10-04T{h:02d}:{m:02d}:00Z",
           "uuid": f"r#{h}{m}", "source": "w"} for h in range(0, 9) for m in (0, 5)]
    post(db, envelope(1, heart_rate=hr, sleep=[
        {"session_end_time": "2026-10-04T06:00:00Z", "duration_seconds": 21600, "uuid": "s", "source": "w",
         "stages": []}]))
    low, avg = query(db, "SELECT hr_low, hr_avg FROM dash.sleep_nights")[0]
    assert low == 50.0
    assert avg == pytest.approx((4 * 50 + 8 * 60) / 12)  # samples 00:00 to 05:55


@pytest.mark.parametrize("tz", ZONES)
def test_wake_date_and_clock_minutes_in_both_zones(make_db, tz):
    db = make_db(tz)
    # 23:30 to 07:00 local, written in UTC for the zone in question.
    if tz == "Europe/Amsterdam":
        end, local_day = "2026-10-04T05:00:00Z", "2026-10-04"
    else:
        end, local_day = "2026-10-04T14:00:00Z", "2026-10-04"
    post(db, envelope(1, sleep=[{"session_end_time": end, "duration_seconds": 27000, "uuid": "s",
                                 "source": "w", "stages": []}]))
    rows = query(db, "SELECT day::text, bed_min, wake_min, time = dash.day_start(day) FROM dash.sleep_nights")
    assert rows == [(local_day, 330, 780, True)]


# ------------------------------------------------------------------ day placement

@pytest.mark.parametrize("tz", ZONES)
def test_day_record_lands_on_its_own_date(make_db, tz):
    db = make_db(tz)
    post(db, envelope(1, daily_totals=[{"date": "2026-10-04", "steps": 5000}]))
    post(db, {"timestamp": "2026-10-04T20:00:00Z", "app_version": "1.23.0", "device": "P",
              "source": "screen_time", "sequence": 2,
              "screen_time": [{"date": "2026-10-04", "total_screen_time_minutes": 90, "apps": []}]})
    assert query(db, "SELECT day::text FROM dash.activity_days") == [("2026-10-04",)]
    assert query(db, "SELECT day::text FROM dash.screen_days") == [("2026-10-04",)]
    post(db, envelope(None, source="healthkit_ios", activity_rings=[{"date": "2026-10-04", "move_kcal": 300}]))
    assert query(db, "SELECT day::text, time = dash.day_start('2026-10-04') FROM dash.ring_days") == [
        ("2026-10-04", True)]
    assert query(db, "SELECT day::text, type FROM dash.records_days ORDER BY type") == [
        ("2026-10-04", "activity_rings"), ("2026-10-04", "daily_totals"), ("2026-10-04", "screen_time")]
    assert query(db, "SELECT type, first_day::text, last_day::text, first_time = dash.day_start('2026-10-04')"
                     " FROM dash.data_types WHERE type = 'activity_rings'") == [
        ("activity_rings", "2026-10-04", "2026-10-04", True)]
    midnight = query(db, "SELECT time, dash.day_start('2026-10-04') FROM dash.activity_days")[0]
    assert midnight[0] == midnight[1]


@pytest.mark.parametrize("tz,utc,local_day", [
    ("Europe/Amsterdam", "2026-10-04T21:30:00Z", "2026-10-04"),     # 23:30 CEST
    ("America/Los_Angeles", "2026-10-05T06:30:00Z", "2026-10-04"),  # 23:30 PDT
])
def test_heart_rate_at_2330_local_is_on_the_local_day(make_db, tz, utc, local_day):
    db = make_db(tz)
    post(db, envelope(1, heart_rate=[{"bpm": 70, "time": utc, "uuid": "r#1", "source": "w"}]))
    assert query(db, "SELECT day::text FROM dash.heart_days") == [(local_day,)]
    assert query(db, "SELECT extract(hour FROM time AT TIME ZONE dash.tz())::int"
                     " FROM dash.heart_rate_hourly") == [(23,)]
    assert query(db, "SELECT day::text FROM dash.records_days") == [(local_day,)]


def test_days_helper_is_a_dense_local_calendar(make_db):
    db = make_db("Europe/Amsterdam")
    rows = query(db, "SELECT day::text, time FROM dash.days('2026-10-24T12:00:00Z', '2026-10-27T12:00:00Z')")
    assert [d for d, _ in rows] == ["2026-10-24", "2026-10-25", "2026-10-26", "2026-10-27"]
    # The clocks go back on 25 October: that day is 25 hours long.
    assert (rows[2][1] - rows[1][1]).total_seconds() == 25 * 3600


def test_tz_and_today_helpers(make_db):
    db = make_db("America/Los_Angeles")
    assert query(db, "SELECT dash.tz(), dash.today() = (now() AT TIME ZONE 'America/Los_Angeles')::date") == [
        ("America/Los_Angeles", True)]


# ------------------------------------------------------------------ daily totals and rings

def test_activity_days_has_floors_elevation_pushes_and_daylight(db):
    post(db, envelope(1, daily_totals=[
        {"date": "2026-11-14", "steps": 9874, "floors_climbed": 14.5, "elevation_gained_meters": 131.4,
         "wheelchair_pushes": 1180},
        {"date": "2026-11-15", "steps": 100, "floors_climbed": "many"}]), install="pixel")
    post(db, envelope(None, source="healthkit_ios", daily_totals=[
        {"date": "2026-11-14", "steps": 8421, "floors_climbed": 14, "time_in_daylight_minutes": 73.6}]),
        install="iphone")
    rows = query(db, "SELECT install, day::text, floors, elevation_m, wheelchair_pushes, daylight_min"
                     " FROM dash.activity_days ORDER BY install, day")
    assert rows == [("iphone", "2026-11-14", 14.0, None, None, 73.6),
                    ("pixel", "2026-11-14", 14.5, 131.4, 1180, None),
                    ("pixel", "2026-11-15", None, None, None, None)]


def test_ring_days_keeps_progress_and_goal_per_ring(db):
    ios = {"source": "healthkit_ios"}
    post(db, envelope(None, **ios, activity_rings=[
        {"date": "2026-11-12", "move_kcal": 412.3, "move_goal_kcal": 500, "exercise_minutes": 34,
         "exercise_goal_minutes": 30, "stand_hours": 9, "stand_goal_hours": 12},
        # An iPhone without a Watch has a Move ring only; a paused day says so.
        {"date": "2026-11-13", "move_kcal": 120, "move_goal_kcal": 500, "paused": True}]), install="iphone")
    # A Watch set up for a child counts Move in minutes.
    post(db, envelope(None, **ios, activity_rings=[
        {"date": "2026-11-12", "move_minutes": 48, "move_goal_minutes": 60, "stand_hours": "nine"}]),
        install="kid")
    rows = query(db, "SELECT install, day::text, move_kcal, move_goal_kcal, move_min, move_goal_min, exercise_min,"
                     " exercise_goal_min, stand_h, stand_goal_h, paused, payload_source, complete"
                     " FROM dash.ring_days ORDER BY install, day")
    assert rows == [
        ("iphone", "2026-11-12", 412.3, 500.0, None, None, 34.0, 30.0, 9.0, 12.0, False, "healthkit_ios", True),
        ("iphone", "2026-11-13", 120.0, 500.0, None, None, None, None, None, None, True, "healthkit_ios", True),
        ("kid", "2026-11-12", None, None, 48.0, 60.0, None, None, None, None, False, "healthkit_ios", True)]


@pytest.mark.parametrize("tz,wake_day", [("Europe/Amsterdam", "2026-11-15"), ("America/Los_Angeles", "2026-11-14")])
def test_walking_measures_and_wrist_temperature_are_measurements(make_db, tz, wake_day):
    db = make_db(tz)
    walk = {"start_time": "2026-11-14T10:00:00Z", "end_time": "2026-11-14T10:20:00Z", "source": "iPhone"}
    post(db, envelope(None, source="healthkit_ios",
                      walking_speed=[{"meters_per_second": 1.2, **walk, "uuid": "A"},
                                     {"meters_per_second": 1.4, **walk, "uuid": "B"}],
                      walking_step_length=[{"meters": 0.72, **walk, "uuid": "C"}],
                      walking_asymmetry=[{"percentage": 2, **walk, "uuid": "D"}],
                      walking_double_support=[{"percentage": 28.5, **walk, "uuid": "E"}],
                      walking_steadiness=[{"percentage": 93.1, "classification": "ok", "uuid": "F",
                                           "start_time": "2026-11-07T09:00:00Z", "end_time": "2026-11-14T09:00:00Z"}],
                      # A night that ends at 06:30 UTC: 07:30 in Amsterdam, 22:30 the evening before in LA.
                      sleeping_wrist_temperature=[{"celsius": 35.92, "start_time": "2026-11-14T22:40:00Z",
                                                   "end_time": "2026-11-15T06:30:00Z", "uuid": "G",
                                                   "source": "Apple Watch"}],
                      breathing_disturbances=[{"count": 3.4, "start_time": "2026-11-14T22:40:00Z",
                                               "end_time": "2026-11-15T06:30:00Z", "uuid": "H",
                                               "source": "Apple Watch"}]))
    rows = query(db, "SELECT type, measure, unit, round(avg::numeric, 2)::float, n FROM dash.measurement_days"
                     " ORDER BY type")
    assert rows == [("breathing_disturbances", "breathing_disturbances", "events/h", 3.4, 1),
                    ("sleeping_wrist_temperature", "sleeping_wrist_temperature", "°C", 35.92, 1),
                    ("walking_asymmetry", "walking_asymmetry", "%", 2.0, 1),
                    ("walking_double_support", "walking_double_support", "%", 28.5, 1),
                    ("walking_speed", "walking_speed", "m/s", 1.3, 2),
                    ("walking_steadiness", "walking_steadiness", "%", 93.1, 1),
                    ("walking_step_length", "walking_step_length", "m", 0.72, 1)]
    # A measure over a stretch of time is on the local day it ended: a night on its wake date.
    assert query(db, "SELECT day::text, time = '2026-11-15T06:30:00Z' FROM dash.measurements"
                     " WHERE type = 'sleeping_wrist_temperature'") == [(wake_day, True)]
    assert query(db, "SELECT day::text, time = '2026-11-15T06:30:00Z', value FROM dash.measurements"
                     " WHERE type = 'breathing_disturbances'") == [(wake_day, True, 3.4)]


# ------------------------------------------------------------------ measurements and workouts

def test_hrv_keeps_rmssd_and_sdnn_apart(db):
    post(db, envelope(1, heart_rate_variability=[
        {"heart_rate_variability_millis": 40.0, "time": "2026-10-04T03:00:00Z", "uuid": "a"}]), install="phone")
    post(db, envelope(None, source="healthkit_ios", heart_rate_variability=[
        {"heart_rate_variability_millis": 55.0, "time": "2026-10-04T03:00:00Z", "uuid": "B"}]), install="phone")
    rows = query(db, "SELECT measure, unit, avg FROM dash.measurement_days ORDER BY measure")
    assert rows == [("rmssd", "ms", 40.0), ("sdnn", "ms", 55.0)]


def test_blood_pressure_gives_two_rows_and_skin_temperature_is_android_only(db):
    post(db, envelope(1, blood_pressure=[{"systolic": 120.0, "diastolic": 80.0,
                                          "time": "2026-10-04T07:00:00Z", "uuid": "bp"}],
                      skin_temperature=[{"delta_celsius": -0.3, "time": "2026-10-04T03:00:00Z", "uuid": "st#1"}]))
    post(db, envelope(None, source="healthkit_ios", skin_temperature=[
        {"delta_celsius": 34.1, "time": "2026-10-04T03:00:00Z", "uuid": "ST"}]))
    rows = query(db, "SELECT type, measure, value, unit FROM dash.measurements ORDER BY type, measure")
    assert rows == [("blood_pressure", "diastolic", 80.0, "mmHg"), ("blood_pressure", "systolic", 120.0, "mmHg"),
                    ("skin_temperature", "delta", -0.3, "°C")]


def test_weight_days_counts_a_weighing_from_two_apps_once(db):
    post(db, envelope(1, weight=[
        {"kilograms": 80.04, "time": "2026-10-04T07:00:00Z", "uuid": "a", "source": "scale"},
        {"kilograms": 80.0, "time": "2026-10-04T07:00:00Z", "uuid": "b", "source": "fit"},
        {"kilograms": 81.0, "time": "2026-10-04T20:00:00Z", "uuid": "c", "source": "scale"},
        {"kilograms": 79.0, "time": "2026-10-01T07:00:00Z", "uuid": "d", "source": "scale"}]))
    rows = query(db, "SELECT day::text, kg, readings, round(kg_7d::numeric, 2)::float FROM dash.weight_days ORDER BY day")
    assert rows[0] == ("2026-10-01", 79.0, 1, 79.0)
    assert rows[1][0:3] == ("2026-10-04", pytest.approx(80.0, abs=0.05), 2)
    assert rows[1][3] == pytest.approx((79.0 + 80.0 + 81.0) / 3, abs=0.02)


@pytest.mark.parametrize("code,activity", [
    ("56", "running"), ("79", "walking"), ("8", "biking"), ("74", "swimming_pool"),
    ("36", "high_intensity_interval_training"), ("0", "other"), ("999", "other"),
])
def test_health_connect_codes_map_to_names(db, code, activity):
    post(db, envelope(1, exercise=[{"type": code, "start_time": "2026-10-04T07:00:00Z",
                                    "end_time": "2026-10-04T07:45:00Z", "duration_seconds": 2700,
                                    "uuid": "e", "source": "w"}]))
    assert query(db, "SELECT activity, type_code, minutes FROM dash.workouts") == [(activity, code, 45.0)]


def test_ios_workout_names_are_kept(db):
    post(db, envelope(None, source="healthkit_ios", exercise=[
        {"type": "downhill_skiing", "start_time": "2026-10-04T07:00:00Z", "end_time": "2026-10-04T08:00:00Z",
         "duration_seconds": 3600, "uuid": "E", "source": "Apple Watch"}]))
    assert query(db, "SELECT activity, minutes FROM dash.workouts") == [("downhill_skiing", 60.0)]


def test_workout_energy_and_distance_are_optional(db):
    def ex(uuid, start, end, **extra):
        return {"type": "56", "start_time": start, "end_time": end, "duration_seconds": 1800,
                "uuid": uuid, "source": "watch", **extra}
    post(db, envelope(1, exercise=[
        ex("a", "2026-10-04T07:00:00Z", "2026-10-04T07:30:00Z", kcal=312.5, meters=5230.0),
        ex("b", "2026-10-04T09:00:00Z", "2026-10-04T09:30:00Z", kcal=140),
        ex("c", "2026-10-04T11:00:00Z", "2026-10-04T11:30:00Z"),
        # Anything but a number is left out, like a missing field.
        ex("d", "2026-10-04T13:00:00Z", "2026-10-04T13:30:00Z", kcal="312", meters=None),
    ]))
    rows = query(db, "SELECT minutes, active_kcal, distance_m FROM dash.workouts ORDER BY time")
    assert rows == [(30.0, 312.5, 5230.0), (30.0, 140.0, None), (30.0, None, None), (30.0, None, None)]


def test_a_resent_workout_gains_its_energy_and_distance(db):
    old = {"type": "56", "start_time": "2026-10-04T07:00:00Z", "end_time": "2026-10-04T07:45:00Z",
           "duration_seconds": 2700, "uuid": "e", "source": "w"}
    post(db, envelope(1, exercise=[old]))
    assert query(db, "SELECT active_kcal, distance_m FROM dash.workouts") == [(None, None)]
    post(db, envelope(2, exercise=[{**old, "kcal": 480.0, "meters": 7400.0}]))
    assert query(db, "SELECT minutes, active_kcal, distance_m FROM dash.workouts") == [(45.0, 480.0, 7400.0)]


def test_a_workout_keeps_its_length_and_has_its_active_minutes(db):
    run = {"type": "running", "start_time": "2026-10-04T07:00:00Z", "end_time": "2026-10-04T07:50:00Z",
           "duration_seconds": 3000, "uuid": "e", "source": "Apple Watch"}
    post(db, envelope(None, source="healthkit_ios", exercise=[run]))
    assert query(db, "SELECT minutes, active_minutes FROM dash.workouts") == [(50.0, None)]
    # Sent again by an app that knows the pauses.
    post(db, envelope(None, source="healthkit_ios", exercise=[{**run, "active_duration_seconds": 2400}]))
    assert query(db, "SELECT minutes, active_minutes FROM dash.workouts") == [(50.0, 40.0)]
    post(db, envelope(None, source="healthkit_ios", exercise=[{**run, "active_duration_seconds": "2400"}]))
    assert query(db, "SELECT minutes, active_minutes FROM dash.workouts") == [(50.0, None)]


def test_steps_hourly_takes_the_max_across_sources(db):
    post(db, envelope(1, steps=[
        {"count": 1000, "start_time": "2026-10-04T08:00:00Z", "end_time": "2026-10-04T09:00:00Z", "uuid": "a", "source": "watch"},
        {"count": 900, "start_time": "2026-10-04T08:00:00Z", "end_time": "2026-10-04T09:00:00Z", "uuid": "b", "source": "phone"}]))
    assert query(db, "SELECT steps, sources FROM dash.steps_hourly") == [(1000, 2)]
    assert query(db, "SELECT source_app, steps FROM dash.steps_raw_days ORDER BY 1") == [("phone", 900), ("watch", 1000)]


def test_installs_lists_ledger_and_pre_ledger_rows(db):
    query(db, "INSERT INTO records (type, ts, uuid, payload_source, data) VALUES"
              " ('weight', now(), 'old', 'health_connect', '{}') RETURNING 1")
    post(db, {"timestamp": "2026-10-04T20:00:00Z", "app_version": "1.23.0", "device": "Pixel 8",
              "source": "screen_time", "sequence": 7,
              "screen_time": [{"date": "2026-10-04", "total_screen_time_minutes": 90, "apps": []}]}, install="p2")
    rows = query(db, "SELECT install, payload_source, platform, device, last_sequence, app_version"
                     " FROM dash.installs ORDER BY install")
    assert rows == [("default", "health_connect", "Android", None, None, None),
                    ("p2", "screen_time", "Screen time", "Pixel 8", 7, "1.23.0")]


def test_one_workout_recorded_by_two_sources_counts_once(db):
    def ex(uuid, source, start, end, secs):
        return {"type": "56", "start_time": start, "end_time": end, "duration_seconds": secs,
                "uuid": uuid, "source": source}
    post(db, envelope(1, exercise=[
        ex("w", "watch", "2026-10-04T07:00:00Z", "2026-10-04T07:50:00Z", 3000),
        ex("p", "phone", "2026-10-04T07:02:00Z", "2026-10-04T07:45:00Z", 2580),
        # A second, separate workout later that day from the phone stays.
        ex("p2", "phone", "2026-10-04T18:00:00Z", "2026-10-04T18:30:00Z", 1800),
    ]))
    rows = query(db, "SELECT source_app, minutes FROM dash.workouts ORDER BY time")
    assert rows == [("watch", 50.0), ("phone", 30.0)]


def test_overlapping_workouts_of_one_source_both_stay(db):
    post(db, envelope(1, exercise=[
        {"type": "56", "start_time": "2026-10-04T07:00:00Z", "end_time": "2026-10-04T07:50:00Z",
         "duration_seconds": 3000, "uuid": "a", "source": "watch"},
        {"type": "79", "start_time": "2026-10-04T07:10:00Z", "end_time": "2026-10-04T07:20:00Z",
         "duration_seconds": 600, "uuid": "b", "source": "watch"}]))
    assert query(db, "SELECT count(*) FROM dash.workouts") == [(2,)]


# ------------------------------------------------------------------ data catalog

def ago(days: float) -> str:
    """An ISO timestamp the given number of days before now."""
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_data_sources_and_types_count_records_and_windows(make_db):
    db = make_db("America/Los_Angeles")
    post(db, envelope(1, heart_rate=[
        {"bpm": 60, "time": "2026-10-01T08:00:00Z", "uuid": "h#1", "source": "watch"},
        {"bpm": 61, "time": "2026-10-02T08:00:00Z", "uuid": "h#2", "source": "watch"},
        {"bucket_start": "2026-10-03T08:00:00Z", "bucket_end": "2026-10-03T08:01:00Z",
         "sample_count": 5, "avg": 70.0, "sources": ["strap", "watch"]},
        {"bucket_start": "2026-10-03T08:01:00Z", "bucket_end": "2026-10-03T08:02:00Z",
         "sample_count": 5, "avg": 71.0}],
        daily_totals=[{"date": "2026-10-02", "steps": 10}]))
    rows = query(db, "SELECT type, source_app, records, windows, first_time AT TIME ZONE 'UTC',"
                     " last_time AT TIME ZONE 'UTC' FROM dash.data_sources ORDER BY type, source_app NULLS FIRST")
    t = datetime
    assert rows == [
        # A day record sits at local midnight of its date, here 07:00 UTC.
        ("daily_totals", None, 1, 0, t(2026, 10, 2, 7), t(2026, 10, 2, 7)),
        ("heart_rate", None, 0, 1, t(2026, 10, 3, 8, 1), t(2026, 10, 3, 8, 1)),
        ("heart_rate", "strap", 0, 1, t(2026, 10, 3, 8), t(2026, 10, 3, 8)),
        ("heart_rate", "watch", 2, 1, t(2026, 10, 1, 8), t(2026, 10, 3, 8)),
    ]
    rows = query(db, "SELECT type, payload_source, records, windows, sources, first_day::text, last_day::text,"
                     " active_days, usual_gap_days, quiet FROM dash.data_types ORDER BY type")
    assert rows == [
        ("daily_totals", "health_connect", 1, 0, [], "2026-10-02", "2026-10-02", 1, 1.0, None),
        # The window with two sources counts once; every day from the 1st to the 3rd has data.
        ("heart_rate", "health_connect", 2, 2, ["strap", "watch"], "2026-10-01", "2026-10-03", 3, 1.0, True),
    ]


def test_data_types_cadence_and_quiet(db):
    post(db, envelope(
        1,
        # Weekly weighings, the newest 3 days ago: four of them in the 28 days up to it.
        weight=[{"kilograms": 80.0, "time": ago(3 + 7 * n), "uuid": f"w{n}"} for n in range(5)],
        # Daily heart rate for 10 days that stopped 4 days ago: twice the usual gap is 2 days.
        heart_rate=[{"bpm": 60, "time": ago(4 + n), "uuid": f"h#{n}", "source": "watch"} for n in range(10)],
        # Daily up to a few hours ago.
        resting_heart_rate=[{"bpm": 55, "time": ago(0.1 + n), "uuid": f"r{n}"} for n in range(5)],
        # One reading: no cadence to compare with.
        vo2_max=[{"vo2_ml_per_min_per_kg": 45.0, "time": ago(40), "uuid": "v"}]))
    rows = {r[0]: r[1:] for r in query(
        db, "SELECT type, active_days, round(usual_gap_days::numeric, 2)::float8, round(days_since::numeric)::int,"
            " quiet FROM dash.data_types")}
    assert rows["weight"] == (4, 7.0, 3, False)
    assert rows["heart_rate"] == (10, 1.0, 4, True)
    assert rows["resting_heart_rate"] == (5, 1.0, 0, False)
    assert rows["vo2_max"] == (1, 1.0, 40, None)


def test_installs_skips_a_payload_without_a_source(db):
    post(db, {"timestamp": "2026-10-04T20:00:00Z", "app_version": "1.23.0", "test": True})
    post(db, envelope(1, daily_totals=[{"date": "2026-10-04", "steps": 10}]))
    assert query(db, "SELECT install, payload_source, platform FROM dash.installs") == [
        ("phone", "health_connect", "Android")]
