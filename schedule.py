"""
Timetable fallback: STM's published schedule (GTFS static) in a small SQLite database.

Used when STM's live API can't be reached (it times out from servers outside Canada). Answers
"which trips call at these stops in the next hour" and hands the result back as a GTFS-Realtime
FeedMessage with no delays, so the existing panel and Near me code works unchanged and every
departure shows as scheduled (is_live = False).

The database is built in the background from the downloaded zip, streaming stop_times.txt
(millions of rows) straight into SQLite, so memory stays small.
"""

import csv
import io
import logging
import os
import sqlite3
import threading
import time
import zipfile
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Set
from zoneinfo import ZoneInfo

logger = logging.getLogger("homeboard.schedule")
TZ = ZoneInfo("America/Montreal")
BATCH = 50_000


def _secs(hms: str) -> Optional[int]:
    """'25:10:00' -> 90600. GTFS times can pass 24:00 for trips after midnight."""
    try:
        h, m, s = hms.strip().split(":")
        return int(h) * 3600 + int(m) * 60 + int(s)
    except (ValueError, AttributeError):
        return None


def _rows(z: zipfile.ZipFile, name: str) -> Iterable[Dict[str, str]]:
    if name not in z.namelist():
        return []
    return csv.DictReader(io.TextIOWrapper(z.open(name), encoding="utf-8-sig"))


def build_db(zip_path: str, db_path: str) -> Dict[str, int]:
    """Build a fresh database next to db_path, then swap it in (readers never see a half-built file)."""
    tmp = db_path + ".building"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = sqlite3.connect(tmp)
    con.executescript("""
        PRAGMA journal_mode = OFF;
        PRAGMA synchronous = OFF;
        CREATE TABLE trips (id INTEGER PRIMARY KEY, trip_id TEXT, route_id TEXT, service_id TEXT,
                            direction_id INTEGER, headsign TEXT);
        CREATE TABLE stop_times (stop_id TEXT, dep INTEGER, trip INTEGER);
        CREATE TABLE calendar (service_id TEXT, days TEXT, start TEXT, end TEXT);
        CREATE TABLE calendar_dates (service_id TEXT, date TEXT, type INTEGER);
    """)
    counts = {}
    with zipfile.ZipFile(zip_path) as z:
        trip_ids: Dict[str, int] = {}
        batch = []
        for row in _rows(z, "trips.txt"):
            tid = len(trip_ids) + 1
            trip_ids[row["trip_id"]] = tid
            d = row.get("direction_id")
            batch.append((tid, row["trip_id"], row.get("route_id", ""), row.get("service_id", ""),
                          int(d) if d not in (None, "") else None, row.get("trip_headsign", "")))
        con.executemany("INSERT INTO trips VALUES (?,?,?,?,?,?)", batch)
        counts["trips"] = len(batch)

        n = 0
        batch = []
        for row in _rows(z, "stop_times.txt"):
            tid = trip_ids.get(row.get("trip_id", ""))
            dep = _secs(row.get("departure_time") or row.get("arrival_time") or "")
            if tid is None or dep is None:
                continue
            batch.append((row["stop_id"], dep, tid))
            if len(batch) >= BATCH:
                con.executemany("INSERT INTO stop_times VALUES (?,?,?)", batch)
                n += len(batch)
                batch = []
        con.executemany("INSERT INTO stop_times VALUES (?,?,?)", batch)
        counts["stop_times"] = n + len(batch)
        del trip_ids

        cal = [(r["service_id"], "".join(r.get(d, "0") or "0" for d in
                ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")),
                r.get("start_date", "00000000"), r.get("end_date", "99999999"))
               for r in _rows(z, "calendar.txt")]
        con.executemany("INSERT INTO calendar VALUES (?,?,?,?)", cal)
        dates = [(r["service_id"], r["date"], int(r.get("exception_type") or 0))
                 for r in _rows(z, "calendar_dates.txt")]
        con.executemany("INSERT INTO calendar_dates VALUES (?,?,?)", dates)
        counts["services"] = len(cal)
        counts["service_exceptions"] = len(dates)

    con.execute("CREATE INDEX st_stop_dep ON stop_times (stop_id, dep)")
    con.execute("CREATE INDEX trips_trip_id ON trips (trip_id)")
    con.commit()
    con.close()
    os.replace(tmp, db_path)
    return counts


class Schedule:
    """Read side. Opens a short-lived connection per query (cheap, and safe across threads)."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._services: Dict[date, Set[str]] = {}
        self._lock = threading.Lock()

    def ready(self) -> bool:
        return os.path.exists(self.db_path)

    def reset(self) -> None:  # after a rebuild
        with self._lock:
            self._services.clear()

    def _connect(self):
        if not getattr(self, "_indexed", None) == os.path.getmtime(self.db_path):
            self._ensure_trip_index()
        return sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)

    def _ensure_trip_index(self) -> None:
        """Index for looking a trip up by its GTFS id (added to databases built before it existed)."""
        with self._lock:
            con = sqlite3.connect(self.db_path)
            try:
                con.execute("CREATE INDEX IF NOT EXISTS trips_trip_id ON trips (trip_id)")
                con.commit()
            finally:
                con.close()
            self._indexed = os.path.getmtime(self.db_path)

    def scheduled_times(self, pairs: List[tuple], near: float) -> Dict[tuple, int]:
        """{(trip_id, stop_id): scheduled epoch} for live rows, to work out their delay.
        The service day is whichever (yesterday or today) puts the scheduled time closest to `near`."""
        if not pairs or not self.ready():
            return {}
        today = datetime.fromtimestamp(near, TZ).date()
        bases = [self._day_start(today - timedelta(days=1)), self._day_start(today)]
        out = {}
        con = self._connect()
        try:
            # Look the trip up by id first, then scan only that stop's rows (via the (stop_id, dep) index).
            q = "SELECT dep FROM stop_times INDEXED BY st_stop_dep WHERE stop_id = ? AND trip = ?"
            for trip_id, stop_id, live_time in pairs:
                row = con.execute("SELECT id FROM trips WHERE trip_id = ?", (trip_id,)).fetchone()
                if row is None:
                    continue
                deps = [d for (d,) in con.execute(q, (stop_id, row[0]))]
                best = None
                for dep in deps:
                    for base in bases:
                        t = int(base + dep)
                        if abs(t - live_time) <= 3 * 3600 and (best is None or abs(t - live_time) < abs(best - live_time)):
                            best = t
                if best is not None:
                    out[(trip_id, stop_id)] = best
        finally:
            con.close()
        return out

    def services_on(self, day: date) -> Set[str]:
        with self._lock:
            if day in self._services:
                return self._services[day]
        ymd = day.strftime("%Y%m%d")
        weekday = day.weekday()
        con = self._connect()
        try:
            active = {sid for sid, days, start, end in con.execute("SELECT * FROM calendar")
                      if start <= ymd <= end and days[weekday:weekday + 1] == "1"}
            for sid, kind in con.execute("SELECT service_id, type FROM calendar_dates WHERE date = ?", (ymd,)):
                if kind == 1:
                    active.add(sid)
                elif kind == 2:
                    active.discard(sid)
        finally:
            con.close()
        with self._lock:
            self._services[day] = active
            if len(self._services) > 4:
                for old in sorted(self._services)[:-4]:
                    del self._services[old]
        return active

    @staticmethod
    def _day_start(day: date) -> float:
        # GTFS times count from "noon minus 12 h" of the service day (right across DST changes).
        return datetime.combine(day, datetime.min.time().replace(hour=12), TZ).timestamp() - 12 * 3600

    def departures(self, stop_ids: List[str], now: float, horizon: int = 3600) -> List[Dict]:
        """Scheduled calls at these stops between now - 30 s and now + horizon."""
        if not stop_ids or not self.ready():
            return []
        today = datetime.fromtimestamp(now, TZ).date()
        out = []
        con = self._connect()
        try:
            marks = ",".join("?" * len(stop_ids))
            # Yesterday's service day too: its 24:xx-27:xx trips run after midnight today.
            for day in (today - timedelta(days=1), today):
                services = self.services_on(day)
                if not services:
                    continue
                base = self._day_start(day)
                lo, hi = int(now - 30 - base), int(now + horizon - base)
                if hi < 0:
                    continue
                q = (f"SELECT st.stop_id, st.dep, t.trip_id, t.route_id, t.service_id, t.direction_id "
                     f"FROM stop_times st JOIN trips t ON t.id = st.trip "
                     f"WHERE st.stop_id IN ({marks}) AND st.dep BETWEEN ? AND ?")
                for stop_id, dep, trip_id, route_id, service_id, direction_id in con.execute(
                        q, [*stop_ids, lo, hi]):
                    if service_id in services:
                        out.append({"stop_id": stop_id, "time": int(base + dep), "trip_id": trip_id,
                                    "route_id": route_id, "direction_id": direction_id})
        finally:
            con.close()
        out.sort(key=lambda d: d["time"])
        return out


def as_feed(departures: List[Dict], key_for_stop: Optional[Dict[str, str]] = None):
    """Wrap scheduled departures as a GTFS-Realtime FeedMessage (no delay field = not live)."""
    from google.transit import gtfs_realtime_pb2
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = int(time.time())
    key_for_stop = key_for_stop or {}
    for i, d in enumerate(departures):
        e = feed.entity.add()
        e.id = f"sched-{i}"
        tu = e.trip_update
        tu.trip.trip_id = d["trip_id"]
        tu.trip.route_id = d["route_id"]
        if d.get("direction_id") is not None:
            tu.trip.direction_id = d["direction_id"]
        stu = tu.stop_time_update.add()
        stu.stop_id = key_for_stop.get(d["stop_id"], d["stop_id"])
        stu.arrival.time = d["time"]
        if d.get("delay") is not None:  # live rows relayed by a browser carry a delay; timetable rows don't
            stu.arrival.delay = int(d["delay"])
    return feed
