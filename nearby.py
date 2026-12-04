"""
"Near me": the buses you can still catch from where you're standing.

Pure functions over the STM realtime feed and the stops table (stops.txt), so they test offline.
Your position is used for this one calculation and never stored or logged.
"""

import math
from datetime import datetime
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Montreal")
WALK_M_PER_MIN = 80      # about 4.8 km/h
DETOUR = 1.3             # streets aren't straight lines
RADIUS_M = 500
FALLBACK_RADIUS_M = 1000
MAX_STOPS = 12
MAX_GROUPS = 10
PER_GROUP = 3


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def walk_minutes(metres: float) -> int:
    return max(1, math.ceil(metres * DETOUR / WALK_M_PER_MIN))


def nearest_stops(stops: Dict[str, list], lat: float, lon: float) -> List[Dict]:
    """Stops within RADIUS_M (else the three nearest within FALLBACK_RADIUS_M), nearest first."""
    # Cheap box filter first: ~9,000 stops, no need for haversine on all of them.
    dlat = FALLBACK_RADIUS_M / 111_000
    dlon = dlat / max(0.2, math.cos(math.radians(lat)))
    found = []
    for stop_id, (name, slat, slon, code) in stops.items():
        if abs(slat - lat) > dlat or abs(slon - lon) > dlon:
            continue
        d = distance_m(lat, lon, slat, slon)
        if d <= FALLBACK_RADIUS_M:
            found.append({"stop_id": stop_id, "code": code, "name": name, "distance_m": round(d)})
    found.sort(key=lambda s: s["distance_m"])
    close = [s for s in found if s["distance_m"] <= RADIUS_M]
    return (close or found[:3])[:MAX_STOPS]


def nearby_departures(feed, stops: Dict[str, list], lat: float, lon: float,
                      label: Callable[[str, str, Optional[int]], Optional[str]],
                      now: float) -> Dict:
    near = nearest_stops(stops, lat, lon)
    if not near:
        return {"stops": 0, "groups": [], "suggestion": None}
    by_key = {}
    for s in near:  # the realtime feed may use either the stop_id or the public stop code
        by_key[s["stop_id"]] = s
        if s["code"]:
            by_key.setdefault(s["code"], s)

    # (route, direction) -> stop_id -> [departures]
    groups: Dict[tuple, Dict[str, list]] = {}
    for entity in (feed.entity if feed is not None else []):
        if not entity.HasField("trip_update"):
            continue
        tu = entity.trip_update
        route = str(tu.trip.route_id).strip() if tu.trip.HasField("route_id") else "?"
        trip_id = tu.trip.trip_id if tu.trip.HasField("trip_id") else ""
        direction_id = tu.trip.direction_id if tu.trip.HasField("direction_id") else None
        for stu in tu.stop_time_update:
            stop = by_key.get(str(stu.stop_id))
            if stop is None:
                continue
            event = stu.arrival if stu.HasField("arrival") else stu.departure if stu.HasField("departure") else None
            if event is None or not event.time or not (-30 <= event.time - now <= 3600):
                continue
            live = event.HasField("delay")
            key = (route, label(route, trip_id, direction_id) or "")
            groups.setdefault(key, {}).setdefault(stop["stop_id"], []).append({
                "arrival_epoch": int(event.time),
                "arrival_time": datetime.fromtimestamp(event.time, TZ).strftime("%H:%M"),
                "is_live": live,
                "delay_seconds": event.delay if live else None,
            })

    stop_info = {s["stop_id"]: s for s in near}
    out = []
    for (route, direction), per_stop in groups.items():
        # The nearest stop this route+direction serves is the one you'd walk to.
        stop_id = min(per_stop, key=lambda sid: stop_info[sid]["distance_m"])
        s = stop_info[stop_id]
        walk = walk_minutes(s["distance_m"])
        deps = sorted(per_stop[stop_id], key=lambda d: d["arrival_epoch"])[:PER_GROUP]
        for d in deps:
            d["catchable"] = (d["arrival_epoch"] - now) / 60 >= walk
            d["leave_in_min"] = max(0, math.floor((d["arrival_epoch"] - now) / 60 - walk))
        catchable = [d for d in deps if d["catchable"]]
        out.append({
            "route_number": route, "direction": direction or None,
            "stop_id": stop_id, "stop_code": s["code"] or None, "stop_name": s["name"],
            "distance_m": s["distance_m"], "walk_min": walk,
            "departures": deps,
            "_next": catchable[0]["arrival_epoch"] if catchable else float("inf"),
        })
    out.sort(key=lambda g: (g["_next"], g["distance_m"]))
    out = out[:MAX_GROUPS]
    for g in out:
        g.pop("_next")
    first = out[0] if out and any(d["catchable"] for d in out[0]["departures"]) else None
    suggestion = None
    if first:
        d = next(d for d in first["departures"] if d["catchable"])
        suggestion = {"route_number": first["route_number"], "direction": first["direction"],
                      "stop_name": first["stop_name"], "walk_min": first["walk_min"],
                      "arrival_epoch": d["arrival_epoch"], "arrival_time": d["arrival_time"]}
    return {"stops": len(near), "groups": out, "suggestion": suggestion}


def nearest_bixi(info: Dict[str, Dict], status: List[Dict], lat: float, lon: float,
                 radius_m: int = 600, fallback_m: int = 1500, limit: int = 4) -> List[Dict]:
    """BIXI stations around you with bikes, e-bikes and free docks, nearest first."""
    found = []
    for st in status:
        sid = str(st.get("station_id"))
        i = info.get(sid)
        if not i or i.get("lat") is None or i.get("lon") is None:
            continue
        d = distance_m(lat, lon, float(i["lat"]), float(i["lon"]))
        if d > fallback_m:
            continue
        bikes = int(st.get("num_bikes_available") or 0)
        ebikes = int(st.get("num_ebikes_available") or 0)
        found.append({
            "station_id": sid, "name": i.get("name") or f"Station {sid}",
            "distance_m": round(d), "walk_min": walk_minutes(d),
            "bikes": bikes, "ebikes": min(ebikes, bikes),  # total bikes, and how many of them are electric
            "docks": int(st.get("num_docks_available") or 0),
            "renting": bool(st.get("is_renting", 1)), "returning": bool(st.get("is_returning", 1)),
        })
    found.sort(key=lambda s: s["distance_m"])
    close = [s for s in found if s["distance_m"] <= radius_m]
    return (close or found[:3])[:limit]
