"""Offline tests for Near me."""
import io
import zipfile

from google.transit import gtfs_realtime_pb2 as pb

import nearby

NOW = 1_800_000_000
# Around Charlevoix métro in Pointe-Saint-Charles (illustrative coordinates).
HERE = (45.4783, -73.5694)
STOPS = {
    "A": ["Charlevoix / Centre", 45.4790, -73.5694, "52001"],   # ~78 m north
    "B": ["Centre / Island", 45.4750, -73.5694, "52002"],       # ~370 m south
    "C": ["Far away", 45.5100, -73.5600, "52003"],             # ~3.6 km
}


def feed(*rows):
    f = pb.FeedMessage()
    f.header.gtfs_realtime_version = "2.0"
    for i, (route, stop, secs, live) in enumerate(rows):
        e = f.entity.add()
        e.id = str(i)
        tu = e.trip_update
        tu.trip.trip_id = f"t{i}"
        tu.trip.route_id = route
        tu.trip.direction_id = 0
        s = tu.stop_time_update.add()
        s.stop_id = stop
        s.arrival.time = NOW + secs
        if live:
            s.arrival.delay = 60
    return f


def label(route, trip, direction_id):
    return "North" if route == "57" else "East"


def test_nearest_stops_within_radius():
    near = nearby.nearest_stops(STOPS, *HERE)
    assert [s["stop_id"] for s in near] == ["A", "B"]
    assert 60 < near[0]["distance_m"] < 100


def test_falls_back_to_nearest_when_nothing_close():
    near = nearby.nearest_stops({"B": STOPS["B"]}, 45.4700, -73.5694)  # B is ~560 m away
    assert [s["stop_id"] for s in near] == ["B"]


def test_departures_catchable_and_suggestion():
    f = feed(("57", "A", 60, True),      # 1 min away, 2 min walk -> missed
             ("57", "A", 600, True),     # catchable
             ("57", "B", 300, False),    # same route at a farther stop: ignored, A is nearer
             ("107", "52002", 480, True),  # matched by stop *code*, 6 min walk to B
             ("57", "C", 120, True))     # too far
    out = nearby.nearby_departures(f, STOPS, *HERE, label, NOW)
    routes = [(g["route_number"], g["stop_id"]) for g in out["groups"]]
    assert routes == [("107", "B"), ("57", "A")]   # 107 is the first one you can actually catch
    g57 = out["groups"][1]
    assert [d["catchable"] for d in g57["departures"]] == [False, True]
    assert out["suggestion"]["route_number"] == "107" and out["suggestion"]["walk_min"] == 6
    assert out["groups"][0]["departures"][0]["leave_in_min"] == 2


def test_no_feed_is_empty_not_an_error():
    out = nearby.nearby_departures(None, STOPS, *HERE, label, NOW)
    assert out["groups"] == [] and out["suggestion"] is None and out["stops"] == 2


def test_parse_gtfs_static_reads_stops_and_skips_stations():
    import app
    zb = io.BytesIO()
    with zipfile.ZipFile(zb, "w") as z:
        z.writestr("trips.txt", "﻿route_id,service_id,trip_id,trip_headsign\n57,a,t1,Nord\n")
        z.writestr("stops.txt", "﻿stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type\n"
                                "52886,52886,Centre / Charlevoix,45.47,-73.56,0\n"
                                "STATION_M118,,Station Charlevoix,45.47,-73.57,1\n")
    data = app.parse_gtfs_static(zb.getvalue())
    assert data["headsigns"] == {"t1": "Nord"}
    assert list(data["stops"]) == ["52886"] and data["stops"]["52886"][0] == "Centre / Charlevoix"


def test_nearest_bixi():
    info = {"1": {"name": "Centre / Charlevoix", "lat": 45.4790, "lon": -73.5694},
            "2": {"name": "Far", "lat": 45.5100, "lon": -73.5600},
            "3": {"name": "Wellington / Island", "lat": 45.4760, "lon": -73.5690}}
    status = [{"station_id": "1", "num_bikes_available": 5, "num_ebikes_available": 2, "num_docks_available": 9, "is_renting": 1},
              {"station_id": "2", "num_bikes_available": 9, "num_docks_available": 1},
              {"station_id": 3, "num_bikes_available": 0, "num_docks_available": 20, "is_renting": 0},
              {"station_id": "4", "num_bikes_available": 1}]
    out = nearby.nearest_bixi(info, status, *HERE)
    assert [s["station_id"] for s in out] == ["1", "3"]
    assert out[0]["bikes"] == 5 and out[0]["ebikes"] == 2 and out[0]["walk_min"] == 2
    assert out[1]["renting"] is False
