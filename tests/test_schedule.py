"""Offline tests for the timetable fallback."""
import zipfile
from datetime import datetime

import schedule
from schedule import TZ


def make_zip(path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("trips.txt", "﻿route_id,service_id,trip_id,trip_headsign,direction_id\n"
                                "57,WEEK,t1,Nord,0\n57,WEEK,t2,Sud,1\n174,WEEK,t3,Ouest,1\n"
                                "57,SAT,t4,Nord,0\n57,WEEK,t5,Nord,0\n57,EXTRA,t6,Nord,0\n")
        z.writestr("stop_times.txt", "﻿trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                                     "t1,08:10:00,08:10:30,52886,1\n"
                                     "t1,08:20:00,08:20:00,99999,2\n"
                                     "t2,08:40:00,08:40:00,52886,1\n"
                                     "t3,07:00:00,07:00:00,60289,1\n"
                                     "t4,08:15:00,08:15:00,52886,1\n"
                                     "t5,24:20:00,24:20:00,52886,1\n"
                                     "t6,08:30:00,08:30:00,52886,1\n")
        # Weekdays in December 2026; Dec 3 is a Thursday.
        z.writestr("calendar.txt", "﻿service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                                   "WEEK,1,1,1,1,1,0,0,20261201,20261231\n"
                                   "SAT,0,0,0,0,0,1,0,20261201,20261231\n")
        z.writestr("calendar_dates.txt", "﻿service_id,date,exception_type\n"
                                         "EXTRA,20261203,1\nWEEK,20261225,2\n")


def at(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=TZ).timestamp()


def test_build_and_query(tmp_path):
    zp, db = tmp_path / "g.zip", tmp_path / "s.sqlite"
    make_zip(zp)
    counts = schedule.build_db(str(zp), str(db))
    assert counts["trips"] == 6 and counts["stop_times"] == 7
    s = schedule.Schedule(str(db))
    deps = s.departures(["52886"], at(2026, 12, 3, 8, 0))
    # t1 (weekday), t6 (added for Dec 3 only), t2; not t4 (Saturday)
    assert [d["trip_id"] for d in deps] == ["t1", "t6", "t2"] and deps[0]["time"] == int(at(2026, 12, 3, 8, 10)) + 30
    later = s.departures(["52886"], at(2026, 12, 3, 8, 35))
    assert [d["trip_id"] for d in later] == ["t2"]


def test_after_midnight_trip_belongs_to_previous_service_day(tmp_path):
    zp, db = tmp_path / "g.zip", tmp_path / "s.sqlite"
    make_zip(zp)
    schedule.build_db(str(zp), str(db))
    s = schedule.Schedule(str(db))
    deps = s.departures(["52886"], at(2026, 12, 4, 0, 5))  # Friday 00:05: Thursday's 24:20 trip
    assert [d["trip_id"] for d in deps] == ["t5"] and deps[0]["time"] == int(at(2026, 12, 4, 0, 20))


def test_removed_service_day(tmp_path):
    zp, db = tmp_path / "g.zip", tmp_path / "s.sqlite"
    make_zip(zp)
    schedule.build_db(str(zp), str(db))
    s = schedule.Schedule(str(db))
    assert s.departures(["52886"], at(2026, 12, 25, 8, 0)) == []  # Christmas: weekday service removed


def test_feed_feeds_existing_panel_code(tmp_path):
    import app
    zp, db = tmp_path / "g.zip", tmp_path / "s.sqlite"
    make_zip(zp)
    schedule.build_db(str(zp), str(db))
    now = at(2026, 12, 3, 8, 0)
    deps = schedule.Schedule(str(db)).departures(["52886"], now)
    feed = schedule.as_feed(deps, {"52886": "52886"})
    panel = {"stops": ["52886"], "routes": {}, "other_routes": True}
    out = app.departures_for(feed, panel, now)
    assert [d["route_number"] for d in out] == ["57", "57", "57"]
    assert all(d["is_live"] is False for d in out)


def test_failed_source_is_not_retried_until_fail_ttl(monkeypatch):
    import app
    calls = []

    def boom():
        calls.append(1)
        return None
    key = "test_fail_key"
    assert app.cached(key, 20, boom, fail_ttl=300) is None
    assert app.cached(key, 20, boom, fail_ttl=300) is None
    assert len(calls) == 1


def test_scheduled_times_for_live_rows(tmp_path):
    zp, db = tmp_path / "g.zip", tmp_path / "s.sqlite"
    make_zip(zp)
    schedule.build_db(str(zp), str(db))
    s = schedule.Schedule(str(db))
    live = int(at(2026, 12, 3, 8, 13))          # t1 planned 08:10:30 at 52886 -> 150 s late
    after_midnight = int(at(2026, 12, 4, 0, 19))  # t5 planned 24:20 on Thursday -> 60 s early
    got = s.scheduled_times([("t1", "52886", live), ("t5", "52886", after_midnight), ("nope", "52886", live)], live)
    assert live - got[("t1", "52886")] == 150
    assert after_midnight - got[("t5", "52886")] == -60
    assert ("nope", "52886") not in got
