"""
Home Departure Board - Flask backend.

Fetches STM (GTFS-Realtime), BIXI (GBFS) and Open-Meteo data and serves it as one JSON payload
(/api/dashboard) plus the single-page front end (index.html).

Run in production with:  gunicorn --workers 1 --threads 4 --bind 127.0.0.1:8001 app:app
(one worker on purpose: the caches and the GTFS headsign table live in memory and are shared by threads).
"""

import csv
import io
import json
import logging
import os
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
import yaml
from flask import Flask, jsonify, request, send_from_directory
from flask_compress import Compress

import extras
import nearby
import schedule

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("homeboard")

try:
    from google.transit import gtfs_realtime_pb2
    GTFS_AVAILABLE = True
except ImportError:  # pragma: no cover
    GTFS_AVAILABLE = False
    logger.warning("gtfs-realtime-bindings not installed; transit will be empty")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("HOMEBOARD_DATA_DIR", os.path.join(BASE_DIR, "data"))
TZ = ZoneInfo("America/Montreal")

app = Flask(__name__)
Compress(app)

# ----------------------------------------------------------------------------------------------------
# Configuration: config.yaml (optional) then environment variables (win).
# ----------------------------------------------------------------------------------------------------

# Pointe-Saint-Charles, neighbourhood centre. Override with LATITUDE / LONGITUDE.
DEFAULT_LOCATION = {"lat": 45.4836, "lon": -73.5590}

# Each panel: which stops to read, and which routes/directions to keep.
#   routes: {route: {directions: [...], direction_ids: [...]}}  a departure on a listed route is kept if its
#           direction label is in `directions` OR its GTFS direction_id is in `direction_ids`.
#   other_routes: keep departures on routes not listed in `routes`.
#   stop_labels: tag shown under a departure, to tell two stops on the same panel apart.
DEFAULT_PANELS = {
    "transit": {  # Home -> Work, first leg. Stops come from STOP_IDS / transit.stop_ids.
        "stops": None,
        "routes": {"57": {"directions": ["North", "Charlevoix, Georges-Vanier, Atwater"]}},
        "other_routes": True,
    },
    "step2": {  # Home -> Work, second leg: 174 west to Air Canada
        "stops": ["60289"],
        "routes": {"174": {"directions": ["West", "Air Canada"], "direction_ids": [1]}},
        "other_routes": False,
    },
    "bus1": {  # Work -> Home: 174 east from Air Canada
        "stops": ["57584"],
        "routes": {"174": {"directions": ["East"], "direction_ids": [0]}},
        "other_routes": False,
    },
    "bus2": {  # Work -> Home: 57 south
        "stops": ["62227", "53699"],
        "routes": {"57": {"directions": ["South", "Guy Concordia", "De L'Eglise"]}},
        "other_routes": False,
        "stop_labels": {"62227": "Dep:Georges-Vanier", "53699": "Dep:Charlevoix"},
    },
}


def _split_env(name: str) -> Optional[List[str]]:
    raw = os.environ.get(name)
    return [s.strip() for s in raw.split(",") if s.strip()] if raw else None


def load_config() -> Dict:
    config: Dict = {}
    path = os.path.join(BASE_DIR, "config.yaml")
    if os.path.exists(path):
        with open(path) as f:
            config = yaml.safe_load(f) or {}
        logger.info("Loaded %s", path)

    transit = config.setdefault("transit", {})
    bixi = config.setdefault("bixi", {})
    location = config.setdefault("location", dict(DEFAULT_LOCATION))

    if os.environ.get("STM_API_KEY"):
        transit["api_key"] = os.environ["STM_API_KEY"]
    if _split_env("STOP_IDS"):
        transit["stop_ids"] = _split_env("STOP_IDS")
    if _split_env("BIXI_STATION_IDS"):
        bixi["station_ids"] = _split_env("BIXI_STATION_IDS")
    if os.environ.get("LATITUDE"):
        location["lat"] = float(os.environ["LATITUDE"])
    if os.environ.get("LONGITUDE"):
        location["lon"] = float(os.environ["LONGITUDE"])

    if os.environ.get("STM_REALTIME"):
        transit["realtime"] = os.environ["STM_REALTIME"].strip().lower() not in ("0", "off", "false", "no")
    transit.setdefault("realtime", True)
    if os.environ.get("STM_BROWSER"):
        transit["browser"] = os.environ["STM_BROWSER"].strip().lower() not in ("0", "off", "false", "no")
    transit.setdefault("browser", True)

    if _split_env("GCAL_ICS_URLS"):
        config["calendar_urls"] = _split_env("GCAL_ICS_URLS")
    config.setdefault("calendar_urls", [])

    transit.setdefault("stop_ids", ["52886", "52887"])
    bixi.setdefault("station_ids", ["486", "889"])  # what the Render deployment used
    config.setdefault("refresh_interval", 30)

    panels = json.loads(json.dumps(DEFAULT_PANELS))  # deep copy
    panels.update(config.get("panels") or {})
    if panels["transit"].get("stops") is None:
        panels["transit"]["stops"] = transit["stop_ids"]
    config["panels"] = panels
    return config


CONFIG = load_config()
# Never log the API key.
logger.info("Location %s, transit stops %s, BIXI stations %s, STM key %s, calendars %d",
            CONFIG["location"], CONFIG["transit"]["stop_ids"], CONFIG["bixi"]["station_ids"],
            "set" if CONFIG["transit"].get("api_key") else "MISSING", len(CONFIG["calendar_urls"]))

HTTP = requests.Session()
HTTP.headers["User-Agent"] = "homeboard/2 (personal departure board)"

# ----------------------------------------------------------------------------------------------------
# Small TTL cache. A lock per key means one upstream request even when several clients ask at once.
# ----------------------------------------------------------------------------------------------------

_cache: Dict[str, Tuple[float, object]] = {}
_cache_locks: Dict[str, threading.Lock] = {}
_cache_guard = threading.Lock()


_failed_until: Dict[str, float] = {}


def cached(key: str, ttl: float, fetch, fail_ttl: float = 0):
    """fail_ttl: after a failure (None), don't try again for this long. Stops a source that times out
    (STM's API from outside Canada) from adding its whole timeout to every page load."""
    with _cache_guard:
        lock = _cache_locks.setdefault(key, threading.Lock())
    with lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        if time.time() < _failed_until.get(key, 0):
            return None
        value = fetch()
        if value is not None:
            _cache[key] = (time.time(), value)
            _failed_until.pop(key, None)
        elif fail_ttl:
            _failed_until[key] = time.time() + fail_ttl
        return value


# ----------------------------------------------------------------------------------------------------
# GTFS static, loaded in the background so start-up isn't blocked:
#   trips.txt -> trip_id: headsign (direction labels)
#   stops.txt -> stop_id: [name, lat, lon, code] (the Near me tab)
# The very large stop_times.txt is never read.
# ----------------------------------------------------------------------------------------------------

GTFS_STATIC_URL = "https://www.stm.info/sites/default/files/gtfs/gtfs_stm.zip"
GTFS_CACHE_FILE = os.path.join(DATA_DIR, "gtfs_static.json")
GTFS_MAX_AGE = 7 * 24 * 3600
TRIP_HEADSIGNS: Dict[str, str] = {}
STOPS: Dict[str, list] = {}


SCHEDULE_DB = os.path.join(DATA_DIR, "schedule.sqlite")
GTFS_ZIP = os.path.join(DATA_DIR, "gtfs_stm.zip")
SCHEDULE = schedule.Schedule(SCHEDULE_DB)


def parse_gtfs_static(zip_source) -> Dict:
    """zip_source: bytes or a path to the zip."""
    headsigns, stops = {}, {}
    if isinstance(zip_source, (bytes, bytearray)):
        zip_source = io.BytesIO(zip_source)
    with zipfile.ZipFile(zip_source) as z:
        with z.open("trips.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                if row.get("trip_id") and row.get("trip_headsign"):
                    headsigns[row["trip_id"]] = row["trip_headsign"]
        with z.open("stops.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                if (row.get("location_type") or "0") not in ("0", ""):
                    continue  # stations, entrances: not boarding points
                try:
                    stops[row["stop_id"]] = [row.get("stop_name", ""), float(row["stop_lat"]),
                                             float(row["stop_lon"]), row.get("stop_code") or ""]
                except (KeyError, ValueError):
                    continue
    return {"headsigns": headsigns, "stops": stops}


def _apply_static(data: Dict) -> None:
    global TRIP_HEADSIGNS, STOPS
    TRIP_HEADSIGNS = data.get("headsigns") or {}
    STOPS = data.get("stops") or {}


def _fresh(path: str) -> bool:
    return os.path.exists(path) and time.time() - os.path.getmtime(path) < GTFS_MAX_AGE


def _load_headsigns_once() -> None:
    """Directions + stops (JSON) and the timetable (SQLite), refreshed weekly from one download."""
    if os.path.exists(GTFS_CACHE_FILE) and not TRIP_HEADSIGNS:
        with open(GTFS_CACHE_FILE) as f:
            _apply_static(json.load(f))
        logger.info("Loaded %d trip headsigns, %d stops from cache", len(TRIP_HEADSIGNS), len(STOPS))
    if _fresh(GTFS_CACHE_FILE) and _fresh(SCHEDULE_DB):
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    logger.info("Downloading STM GTFS static data")
    with HTTP.get(GTFS_STATIC_URL, timeout=120, stream=True) as r:
        r.raise_for_status()
        with open(GTFS_ZIP + ".part", "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    os.replace(GTFS_ZIP + ".part", GTFS_ZIP)
    try:
        data = parse_gtfs_static(GTFS_ZIP)
        _apply_static(data)
        tmp = GTFS_CACHE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, GTFS_CACHE_FILE)
        del data
        logger.info("Loaded %d trip headsigns, %d stops from STM", len(TRIP_HEADSIGNS), len(STOPS))
        started = time.time()
        counts = schedule.build_db(GTFS_ZIP, SCHEDULE_DB)
        SCHEDULE.reset()
        logger.info("Timetable built in %.0f s: %s", time.time() - started, counts)
    finally:
        os.remove(GTFS_ZIP)
    old = os.path.join(DATA_DIR, "trip_headsigns.json")  # v2's cache, superseded
    if os.path.exists(old):
        os.remove(old)


def _headsign_loop() -> None:
    while True:
        try:
            _load_headsigns_once()
        except Exception as e:
            logger.error("GTFS static load failed: %s (directions fall back to Inbound/Outbound)", e)
        time.sleep(6 * 3600)


if os.environ.get("HOMEBOARD_SKIP_GTFS_STATIC") != "1":
    threading.Thread(target=_headsign_loop, daemon=True, name="gtfs-static").start()

# ----------------------------------------------------------------------------------------------------
# STM real-time
# ----------------------------------------------------------------------------------------------------

STM_GTFS_REALTIME_URL = "https://api.stm.info/pub/od/gtfs-rt/ic/v2/tripUpdates"

CUSTOM_TERMINUS_MAP = {
    "107": {"West": "Verdun", "East": "Square Victoria"},
    "71": {"North": "Guy Concordia", "South": "De L'Eglise"},
    "57": {"North": "Charlevoix, Georges-Vanier, Atwater"},
    "174": {"West": "Air Canada"},
}
FRENCH_DIRECTIONS = {"Nord": "North", "Sud": "South", "Est": "East", "Ouest": "West"}


def cardinal_from_headsign(headsign: Optional[str]) -> Optional[str]:
    """'Nord', 'Ouest via ...' -> 'North', 'West'. None when the headsign isn't a compass direction."""
    if not headsign:
        return None
    first = headsign.split()[0]
    return FRENCH_DIRECTIONS.get(first) or (first if first in FRENCH_DIRECTIONS.values() else None)


def direction_label(route_id: str, trip_id: str, direction_id: Optional[int]) -> Optional[str]:
    cardinal = cardinal_from_headsign(TRIP_HEADSIGNS.get(trip_id))
    if cardinal:
        return CUSTOM_TERMINUS_MAP.get(route_id, {}).get(cardinal, cardinal)
    return {0: "Outbound", 1: "Inbound"}.get(direction_id)


def fetch_stm_feed():
    """Download the whole STM trip-updates feed once; every panel filters this one copy."""
    api_key = CONFIG["transit"].get("api_key")
    if not api_key or not GTFS_AVAILABLE:
        return None
    try:
        r = HTTP.get(STM_GTFS_REALTIME_URL, timeout=(3, 10),  # fail fast when STM blocks the server
                     headers={"apikey": api_key, "Accept": "application/x-protobuf"})
        r.raise_for_status()
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(r.content)
        logger.info("STM feed: %d bytes, %d entities", len(r.content), len(feed.entity))
        return feed
    except requests.HTTPError as e:
        logger.error("STM API HTTP %s (check STM_API_KEY)", e.response.status_code)
    except Exception as e:
        logger.error("STM feed error: %s", e)
    return None


def get_stm_feed():
    """Live feed, or None. A failure is remembered for 5 minutes so the board doesn't wait on it."""
    if not CONFIG["transit"].get("realtime", True):
        return None
    return cached("stm_feed", 20, fetch_stm_feed, fail_ttl=300)


_code_index: Dict[str, str] = {}


def static_stop_id(key: str) -> Optional[str]:
    """Panels list stops the way the live feed names them; map to the timetable's stop_id."""
    if key in STOPS:
        return key
    if len(_code_index) == 0 and STOPS:
        for sid, row in STOPS.items():
            if row[3]:
                _code_index.setdefault(row[3], sid)
    return _code_index.get(key)


def scheduled_feed(stop_keys: List[str]):
    """Timetable departures for these stops in the next hour, as a feed (every call 'scheduled')."""
    if not SCHEDULE.ready():
        return None
    key_for = {}
    for k in stop_keys:
        sid = static_stop_id(str(k))
        if sid:
            key_for[sid] = str(k)
    try:
        deps = SCHEDULE.departures(list(key_for), time.time())
    except Exception as e:
        logger.error("Timetable query failed: %s", e)
        return None
    return schedule.as_feed(deps, key_for)


def panel_stop_keys() -> List[str]:
    keys = []
    for panel in CONFIG["panels"].values():
        keys += [str(s) for s in panel.get("stops") or []]
    return sorted(set(keys))


# ----------------------------------------------------------------------------------------------------
# Live data relayed by the browser. STM's API answers browsers in Canada but not this server, so the page
# fetches STM's feed itself, keeps only the stops it was asked about, and posts those rows here.
# ----------------------------------------------------------------------------------------------------

BROWSER_LIVE_MAX_AGE = 90
_browser_live = {"at": 0.0, "stops": set(), "rows": []}
_browser_lock = threading.Lock()


def browser_live_for(stop_keys: List[str]):
    """Feed built from the browser's latest rows, if they're fresh and cover every one of these stops."""
    with _browser_lock:
        snap = dict(_browser_live)
    if not stop_keys or time.time() - snap["at"] > BROWSER_LIVE_MAX_AGE:
        return None
    if not set(stop_keys) <= snap["stops"]:
        return None
    wanted = set(stop_keys)
    rows = [r for r in snap["rows"] if r["stop_id"] in wanted]
    return schedule.as_feed(rows)


def transit_feed():
    """(feed, status): live (from the browser or the server) when available, else the timetable.
    status: ok | scheduled | no_key | error."""
    relayed = browser_live_for(panel_stop_keys())
    if relayed is not None:
        return relayed, "ok"
    live = get_stm_feed() if CONFIG["transit"].get("api_key") else None
    if live is not None:
        return live, "ok"
    sched = cached("scheduled_feed", 20, lambda: scheduled_feed(panel_stop_keys()))
    if sched is not None:
        return sched, "scheduled"
    return None, "no_key" if not CONFIG["transit"].get("api_key") else "error"


def departures_for(feed, panel: Dict, now: Optional[float] = None) -> List[Dict]:
    if feed is None:
        return []
    now = time.time() if now is None else now
    stops = {str(s) for s in panel.get("stops") or []}
    routes = panel.get("routes") or {}
    other_routes = panel.get("other_routes", False)
    labels = panel.get("stop_labels") or {}

    found = []
    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue
        tu = entity.trip_update
        route_id = str(tu.trip.route_id).strip() if tu.trip.HasField("route_id") else "N/A"
        trip_id = tu.trip.trip_id if tu.trip.HasField("trip_id") else ""
        direction_id = tu.trip.direction_id if tu.trip.HasField("direction_id") else None
        for stu in tu.stop_time_update:
            stop_id = str(stu.stop_id)
            if stop_id not in stops:
                continue
            event = stu.arrival if stu.HasField("arrival") else stu.departure if stu.HasField("departure") else None
            if event is None or not event.time:
                continue
            seconds = event.time - now
            if not (-30 <= seconds <= 3600):
                continue
            direction = direction_label(route_id, trip_id, direction_id)
            rule = routes.get(route_id)
            if rule is not None:
                if not (direction in rule.get("directions", []) or direction_id in rule.get("direction_ids", [])):
                    continue
            elif not other_routes:
                continue
            is_live = event.HasField("delay")
            found.append({
                "route_number": route_id,
                "direction": direction,
                "direction_id": direction_id,
                "arrival_epoch": int(event.time),
                "arrival_minutes": max(0, int(seconds // 60)),
                "arrival_time": datetime.fromtimestamp(event.time, TZ).strftime("%H:%M"),
                "trip_id": trip_id,
                "is_live": is_live,
                "delay_seconds": event.delay if is_live else None,
                "stop_id": stop_id,
                "stop_name": labels.get(stop_id),
            })

    found.sort(key=lambda d: d["arrival_epoch"])
    per_key: Dict[str, int] = {}
    result = []
    for d in found:  # at most 2 per route+direction, 10 in all
        k = f"{d['route_number']}_{d['direction']}"
        if per_key.get(k, 0) < 2:
            per_key[k] = per_key.get(k, 0) + 1
            result.append(d)
    return result[:10]


# ----------------------------------------------------------------------------------------------------
# BIXI
# ----------------------------------------------------------------------------------------------------

BIXI_STATUS_URL = "https://gbfs.velobixi.com/gbfs/en/station_status.json"
BIXI_INFO_URL = "https://gbfs.velobixi.com/gbfs/en/station_information.json"


def fetch_bixi_names() -> Optional[Dict[str, str]]:
    try:
        r = HTTP.get(BIXI_INFO_URL, timeout=10)
        r.raise_for_status()
        return {str(s["station_id"]): s.get("name", "") for s in r.json()["data"]["stations"]}
    except Exception as e:
        logger.error("BIXI station info error: %s", e)
        return None


def fetch_bixi_status() -> Optional[List[Dict]]:
    try:
        r = HTTP.get(BIXI_STATUS_URL, timeout=10)
        r.raise_for_status()
        return r.json()["data"]["stations"]
    except Exception as e:
        logger.error("BIXI status error: %s", e)
        return None


def bixi_stations(station_ids: List[str]) -> Optional[List[Dict]]:
    status = cached("bixi_status", 60, fetch_bixi_status)
    if status is None:
        return None
    names = cached("bixi_names", 24 * 3600, fetch_bixi_names) or {}
    by_id = {str(s.get("station_id")): s for s in status}
    out = []
    for sid in map(str, station_ids):  # keep the configured order
        s = by_id.get(sid)
        if not s:
            logger.warning("BIXI station %s not in feed", sid)
            continue
        ebikes = s.get("num_ebikes_available")
        out.append({
            "station_id": sid,
            "name": names.get(sid) or f"Station {sid}",
            "bikes_available": s.get("num_bikes_available", 0),
            "ebikes_available": ebikes,
            "docks_available": s.get("num_docks_available", 0),
            "is_renting": bool(s.get("is_renting", True)),
            "is_returning": bool(s.get("is_returning", True)),
        })
    return out


# ----------------------------------------------------------------------------------------------------
# Weather + air quality (Open-Meteo). One forecast call covers current, +3 h and sunrise/sunset.
# ----------------------------------------------------------------------------------------------------

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AQI_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"

WEATHER_CODES = {
    0: "Clear", 1: "Mainly Clear", 2: "Partly Cloudy", 3: "Overcast", 45: "Foggy", 48: "Rime Fog",
    51: "Light Drizzle", 53: "Drizzle", 55: "Dense Drizzle", 56: "Freezing Drizzle", 57: "Freezing Drizzle",
    61: "Light Rain", 63: "Rain", 65: "Heavy Rain", 66: "Freezing Rain", 67: "Heavy Freezing Rain",
    71: "Light Snow", 73: "Snow", 75: "Heavy Snow", 77: "Snow Grains", 80: "Rain Showers",
    81: "Rain Showers", 82: "Violent Showers", 85: "Snow Showers", 86: "Heavy Snow Showers",
    95: "Thunderstorm", 96: "Thunderstorm, Hail", 99: "Thunderstorm, Hail",
}


def fetch_weather() -> Optional[Dict]:
    loc = CONFIG["location"]
    params = {
        "latitude": loc["lat"], "longitude": loc["lon"], "timezone": "America/Montreal", "forecast_days": 2,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,"
                   "wind_speed_10m,wind_direction_10m,precipitation",
        "hourly": "temperature_2m,precipitation_probability,apparent_temperature,weather_code",
        "daily": "sunrise,sunset",
    }
    try:
        r = HTTP.get(OPEN_METEO_URL, params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
        cur = data["current"]
        hourly = data.get("hourly", {})
        times = hourly.get("time", [])
        hour_key = cur["time"][:13] + ":00"  # "2026-12-02T15:15" -> "2026-12-02T15:00"
        i = times.index(hour_key) if hour_key in times else None
        temps = hourly.get("temperature_2m", [])
        pops = hourly.get("precipitation_probability", [])
        temp_3h = temps[i + 3] if i is not None and i + 3 < len(temps) else None
        pop_next_3h = max(pops[i:i + 4]) if i is not None and pops[i:i + 4] else None
        daily = data.get("daily", {})
        hm = lambda s: s[11:16] if s else "N/A"  # noqa: E731
        units = data.get("current_units", {})
        feels_h = hourly.get("apparent_temperature", [])
        codes_h = hourly.get("weather_code", [])
        hours = [{"time": datetime.fromisoformat(t).replace(tzinfo=TZ),
                  "feels_like": feels_h[k] if k < len(feels_h) else None,
                  "pop": pops[k] if k < len(pops) else None,
                  "code": codes_h[k] if k < len(codes_h) else None} for k, t in enumerate(times)]
        return {
            "_hourly": hours,  # used server-side (toddler outfit), stripped before sending
            "temperature": cur["temperature_2m"],
            "feels_like": cur.get("apparent_temperature"),
            "condition": WEATHER_CODES.get(cur.get("weather_code"), "Unknown"),
            "weather_code": cur.get("weather_code"),
            "humidity": cur.get("relative_humidity_2m"),
            "wind_speed": cur.get("wind_speed_10m"),
            "wind_direction": cur.get("wind_direction_10m"),
            "precipitation_probability": pop_next_3h if pop_next_3h is not None else 0,
            "temp_3h": temp_3h,
            "sunrise": hm((daily.get("sunrise") or [None])[0]),
            "sunset": hm((daily.get("sunset") or [None])[0]),
            "units": {"temperature": units.get("temperature_2m", "°C"),
                      "wind_speed": units.get("wind_speed_10m", "km/h")},
        }
    except Exception as e:
        logger.error("Weather error: %s", e)
        return None


def aqi_category(value: float) -> Tuple[str, str]:
    """US AQI bands (the categories the front end shows)."""
    for limit, name, sev in ((50, "Good", "info"), (100, "Moderate", "info"),
                             (150, "Unhealthy for Sensitive Groups", "warning"), (200, "Unhealthy", "warning"),
                             (300, "Very Unhealthy", "critical")):
        if value <= limit:
            return name, sev
    return "Hazardous", "critical"


def fetch_aqi() -> Optional[Dict]:
    loc = CONFIG["location"]
    try:
        r = HTTP.get(OPEN_METEO_AQI_URL, timeout=10, params={
            "latitude": loc["lat"], "longitude": loc["lon"], "timezone": "America/Montreal",
            "current": "us_aqi,pm2_5,pm10"})
        r.raise_for_status()
        cur = r.json()["current"]
        value = cur.get("us_aqi")
        if value is None:
            return None
        category, severity = aqi_category(value)
        return {"value": int(round(value)), "category": category, "severity": severity,
                "pm2_5": cur.get("pm2_5"), "pm10": cur.get("pm10")}
    except Exception as e:
        logger.error("AQI error: %s", e)
        return None


def get_weather() -> Optional[Dict]:
    weather = cached("weather", 300, fetch_weather)
    if weather is None:
        return None
    weather = {k: v for k, v in weather.items() if k != "_hourly"}
    aqi = cached("aqi", 900, fetch_aqi)
    if aqi:
        weather["aqi"] = aqi
    return weather


# ----------------------------------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------------------------------

def get_metro():
    if not CONFIG["transit"].get("realtime", True):
        return None
    return cached("metro", 60, lambda: extras.fetch_metro_status(HTTP, CONFIG["transit"].get("api_key")),
                  fail_ttl=300)


def get_calendar():
    return cached("calendar", 300, lambda: extras.fetch_calendar(HTTP, CONFIG["calendar_urls"]))


def compute_pickups():
    loc = CONFIG["location"]
    layers = extras.load_collection_geojsons(HTTP, os.path.join(DATA_DIR, "collectes"))
    return extras.pickups_for(layers, loc["lat"], loc["lon"], datetime.now(TZ).date()) if layers else None


def get_pickups():
    # Keyed by date so "Today"/"Tomorrow" roll over at midnight.
    return cached(f"pickups_{datetime.now(TZ).date()}", 6 * 3600, compute_pickups)


def build_today(weather_full: Optional[Dict], bixi: Optional[List[Dict]], metro, calendar, pickups) -> Dict:
    stations = bixi or []
    first, last = (stations[0], stations[-1]) if stations else (None, None)
    w = {k: v for k, v in (weather_full or {}).items() if k != "_hourly"}

    def safe(fn, *args):  # one card failing must never take the board down
        try:
            return fn(*args)
        except Exception as e:
            logger.exception("Today card %s failed: %s", getattr(fn, "__name__", fn), e)
            return None

    hourly = (weather_full or {}).get("_hourly") or []
    return {
        "metro": metro,
        "bike": {"to_work": safe(extras.bike_advice, w, first, last),
                 "to_home": safe(extras.bike_advice, w, last, first)},
        "outfit": safe(extras.toddler_outfit, hourly, datetime.now(TZ)) if hourly else None,
        "calendar": calendar,
        "pickups": pickups,
    }


_pool = ThreadPoolExecutor(max_workers=8)


def build_dashboard() -> Dict:
    panels = CONFIG["panels"]
    f_feed = _pool.submit(transit_feed)
    f_bixi = _pool.submit(bixi_stations, CONFIG["bixi"]["station_ids"])
    f_weather = _pool.submit(get_weather)
    f_metro = _pool.submit(get_metro)
    f_cal = _pool.submit(get_calendar)
    f_pick = _pool.submit(get_pickups)
    (feed, stm_status), bixi, weather = f_feed.result(), f_bixi.result(), f_weather.result()
    metro, calendar = f_metro.result(), f_cal.result()
    try:  # the first run downloads the city's collection maps; don't hold the board for it
        pickups = f_pick.result(timeout=5)
    except Exception:
        pickups = None
    weather_full = _cache.get("weather", (0, None))[1]
    now = time.time()
    dep = lambda name: departures_for(feed, panels[name], now)  # noqa: E731
    return {
        "transit": {"departures": dep("transit")},
        "step2": {"departures": dep("step2")},
        "workHome": {"bus1": dep("bus1"), "bus2": dep("bus2")},
        "bixi": {"stations": bixi or []},
        "weather": weather or {},
        "today": build_today(weather_full, bixi, metro, calendar, pickups),
        "sources": {
            "metro": "no_key" if not CONFIG["transit"].get("api_key") else
                     "off" if not CONFIG["transit"].get("realtime", True) else
                     ("ok" if metro is not None else "error"),
            "calendar": "off" if not CONFIG["calendar_urls"] else ("ok" if calendar is not None else "error"),
            "pickups": "ok" if pickups is not None else "error",
            "stm": stm_status,
            "bixi": "ok" if bixi is not None else "error",
            "weather": "ok" if weather is not None else "error",
        },
        "server_epoch": now,
        "last_updated": datetime.fromtimestamp(now, TZ).isoformat(),
        "refresh_interval": CONFIG["refresh_interval"],
    }


@app.route("/api/dashboard")
def api_dashboard():
    return jsonify(build_dashboard())


@app.route("/api/transit")
def api_transit():
    feed, status = transit_feed()
    return jsonify({"departures": departures_for(feed, CONFIG["panels"]["transit"]), "status": status})


@app.route("/api/bixi")
def api_bixi():
    return jsonify({"stations": bixi_stations(CONFIG["bixi"]["station_ids"]) or []})


@app.route("/api/weather")
def api_weather():
    return jsonify(get_weather() or {})


@app.route("/api/nearby", methods=["POST"])
def api_nearby():
    """Buses you can catch from a position. POST (not GET) so coordinates never land in access logs."""
    body = request.get_json(silent=True) or {}
    try:
        lat, lon = float(body["lat"]), float(body["lon"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "lat and lon required"}), 400
    if not STOPS:
        return jsonify({"status": "loading", "groups": [], "suggestion": None,
                        "server_epoch": time.time()})
    near = nearby.nearest_stops(STOPS, lat, lon)
    near_keys = sorted({k for s in near for k in (s["stop_id"], s["code"]) if k})
    status = "ok"
    feed = None
    if near:
        # Browser rows cover a stop under its id or its public code; either will do.
        with _browser_lock:
            covered, fresh = set(_browser_live["stops"]), time.time() - _browser_live["at"] <= BROWSER_LIVE_MAX_AGE
        if fresh and all(s["stop_id"] in covered or (s["code"] and s["code"] in covered) for s in near):
            feed = browser_live_for([k for k in near_keys if k in covered])
    if feed is None:
        feed = get_stm_feed() if CONFIG["transit"].get("api_key") else None
    if feed is None:  # live data unreachable: use the timetable for the stops around you
        feed = scheduled_feed([s["stop_id"] for s in near]) if near else None
        status = "scheduled" if feed is not None else (
            "no_key" if not CONFIG["transit"].get("api_key") else "error")
    result = nearby.nearby_departures(feed, STOPS, lat, lon, direction_label, time.time())
    result.update(status=status, server_epoch=time.time(), stop_keys=near_keys)
    return jsonify(result)


@app.route("/api/client-config")
def api_client_config():
    """What the page needs to fetch STM itself. The board is only reachable over your tailnet."""
    t = CONFIG["transit"]
    enabled = bool(t.get("browser", True) and t.get("api_key"))
    resp = jsonify({
        "stm_browser": enabled,
        "stm_key": t.get("api_key") if enabled else None,
        "stm_url": STM_GTFS_REALTIME_URL,
        "panel_stops": panel_stop_keys(),
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/live", methods=["POST"])
def api_live():
    """Rows the browser kept from STM's feed: [{stop_id, time, delay, trip_id, route_id, direction_id}]."""
    if not CONFIG["transit"].get("browser", True):
        return jsonify({"error": "browser relay off"}), 403
    origin = request.headers.get("Origin")
    if origin and origin.rstrip("/") != request.host_url.rstrip("/") and \
            origin.split("://")[-1] != request.host:
        return jsonify({"error": "cross-origin"}), 403
    body = request.get_json(silent=True) or {}
    stops, rows = body.get("stops"), body.get("rows")
    if not isinstance(stops, list) or not isinstance(rows, list) or len(stops) > 300 or len(rows) > 5000:
        return jsonify({"error": "bad body"}), 400
    clean = []
    for r in rows:
        try:
            clean.append({
                "stop_id": str(r["stop_id"])[:32], "time": int(r["time"]),
                "delay": None if r.get("delay") is None else int(r["delay"]),
                "trip_id": str(r.get("trip_id", ""))[:64], "route_id": str(r.get("route_id", ""))[:16],
                "direction_id": None if r.get("direction_id") is None else int(r["direction_id"]),
            })
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "bad row"}), 400
    # STM's feed gives predicted times but no delay. Everything in it is a live prediction, so work out
    # the delay against the timetable (0 when the trip isn't in it), which also marks the row as live.
    missing = [r for r in clean if r["delay"] is None]
    if missing:
        try:
            sched = SCHEDULE.scheduled_times(
                [(r["trip_id"], static_stop_id(r["stop_id"]) or r["stop_id"], r["time"]) for r in missing],
                time.time())
        except Exception as e:
            logger.error("Delay lookup failed: %s", e)
            sched = {}
        for r in missing:
            planned = sched.get((r["trip_id"], static_stop_id(r["stop_id"]) or r["stop_id"]))
            r["delay"] = r["time"] - planned if planned is not None else 0
    with _browser_lock:
        _browser_live.update(at=time.time(), stops={str(x)[:32] for x in stops}, rows=clean)
    return jsonify({"ok": True, "rows": len(clean)})


@app.route("/api/health")
def health():
    hit = _cache.get("stm_feed")
    return jsonify({
        "status": "healthy",
        "timestamp": datetime.now(TZ).isoformat(),
        "stm_key": bool(CONFIG["transit"].get("api_key")),
        "trip_headsigns": len(TRIP_HEADSIGNS),
        "stops": len(STOPS),
        "timetable": SCHEDULE.ready(),
        "browser_live_age_s": round(time.time() - _browser_live["at"], 1) if _browser_live["at"] else None,
        "stm_live_retry_in_s": max(0, round(_failed_until.get("stm_feed", 0) - time.time())) or None,
        "stm_feed_age_s": round(time.time() - hit[0], 1) if hit else None,
    })


@app.route("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/manifest.json")
def manifest():
    return send_from_directory(BASE_DIR, "manifest.json", mimetype="application/manifest+json")


if __name__ == "__main__":
    # Local development only. Debug (and its in-browser console) only when asked for, and only on localhost.
    port = int(os.environ.get("PORT", 5001))
    debug = os.environ.get("FLASK_DEBUG") == "1"
    host = "127.0.0.1" if debug else os.environ.get("HOST", "127.0.0.1")
    logger.info("Serving on http://%s:%d (debug=%s)", host, port, debug)
    app.run(host=host, port=port, debug=debug)
